(*
 * Copyright (C) 2025 Vates.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU Lesser General Public License as published
 * by the Free Software Foundation; version 2.1 only. with the special
 * exception on linking described in file LICENSE.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU Lesser General Public License for more details.
 *)

module D = Debug.Make (struct let name = __MODULE__ end)

open D

let run_tool tool ?(replace_fds = []) ?input_fd ?output_fd
    (_progress_cb : int -> unit) (args : string list) =
  info "Executing %s %s" tool (String.concat " " args) ;
  (* with_logfile_fd takes a name without slashes *)
  let log_name = Filename.basename tool in
  let open Forkhelpers in
  match
    with_logfile_fd log_name (fun log_fd ->
        let pid =
          safe_close_and_exec input_fd output_fd (Some log_fd) replace_fds tool
            args
        in
        let _, status = waitpid pid in
        if status <> Unix.WEXITED 0 then (
          error "qcow-tool failed, returning VDI_IO_ERROR" ;
          raise
            (Api_errors.Server_error
               (Api_errors.vdi_io_error, ["Device I/O errors"])
            )
        )
    )
  with
  | Success (out, _) ->
      debug "%s successful export (%s)" tool out
  | Failure (out, _e) ->
      error "%s output: %s" tool out ;
      raise (Api_errors.Server_error (Api_errors.vdi_io_error, [out]))

let read_json pipe_reader =
  let ic = Unix.in_channel_of_descr pipe_reader in
  let buf = Buffer.create 4096 in
  let json = Yojson.Basic.from_channel ~buf ~fname:"header.json" ic in
  In_channel.close ic ; json

let parse_header_aux pipe_reader =
  let json = read_json pipe_reader in
  let cluster_size =
    1 lsl Yojson.Basic.Util.(member "cluster_bits" json |> to_int)
  in
  (cluster_size, json)

let parse_header pipe_reader =
  let cluster_size, json = parse_header_aux pipe_reader in
  let cluster_list =
    Yojson.Basic.Util.(member "data_clusters" json |> to_list |> List.map to_int)
  in
  (cluster_size, cluster_list)

let parse_header_qemu_img (map_pipe_reader, info_pipe_reader) =
  let info_json = read_json info_pipe_reader in
  let cluster_size =
    Yojson.Basic.Util.(member "cluster-size" info_json |> to_int)
  in
  let map_json = read_json map_pipe_reader in
  let cluster_list =
    Yojson.Basic.Util.(
      map_json
      |> to_list
      |> List.filter_map (fun i ->
          let present = member "data" i |> to_bool in
          if present then
            let start = member "start" i |> to_int in
            let start_cluster = start / cluster_size in
            let end_cluster =
              (start + (member "length" i |> to_int) - 1) / cluster_size
            in
            Some (start_cluster, end_cluster)
          else
            None
      )
    )
  in
  (cluster_size, cluster_list)

let parse_header_interval pipe_reader =
  let cluster_size, json = parse_header_aux pipe_reader in
  let cluster_list =
    Yojson.Basic.Util.(
      member "data_clusters" json
      |> to_list
      |> List.map (fun x ->
          match to_list x with
          | x :: y :: _ ->
              (to_int x, to_int y)
          | _ ->
              raise (Invalid_argument "Invalid JSON")
      )
    )
  in
  (cluster_size, cluster_list)

module Qcow = struct
  let qemu_img = "/usr/bin/qemu-img"

  let read_header ?(backing_chain = false) qcow_path =
    let progress_cb _ = () in
    let run_in_thread tool args pipe_writer replace_fds =
      Thread.create
        (fun () ->
          Xapi_stdext_pervasives.Pervasiveext.finally
            (fun () ->
              run_tool tool progress_cb args ~output_fd:pipe_writer ~replace_fds
            )
            (fun () -> Unix.close pipe_writer)
        )
        ()
    in

    let map_pipe_reader, map_pipe_writer = Unix.pipe ~cloexec:true () in
    let (_ : Thread.t) =
      run_in_thread qemu_img
        ["map"; qcow_path; "--output=json"]
        map_pipe_writer []
    in

    let info_pipe_reader, info_pipe_writer = Unix.pipe ~cloexec:true () in
    let info_args =
      ["info"; qcow_path; "--output=json"]
      @
      if backing_chain then
        ["--backing-chain"]
      else
        []
    in
    let (_ : Thread.t) = run_in_thread qemu_img info_args info_pipe_writer [] in

    (map_pipe_reader, info_pipe_reader)

  let parse_header qcow_path =
    let pipe, _ = read_header qcow_path in
    parse_header pipe

  let parse_header_interval qcow_path =
    let pipes = read_header qcow_path in
    parse_header_qemu_img pipes
end
