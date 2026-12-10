#
# test_qcow2_to_stdout.py: tests for python3/libexec/qcow2-to-stdout.py
#

import io
import json
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock

from python3.tests.import_helper import import_file_as_module

qcow2_to_stdout = import_file_as_module("python3/libexec/qcow2-to-stdout.py")

CLUSTER_SIZE = 65536  # Default cluster size of qcow2-to-stdout
L2_OFFSET_MASK = 0x00FFFFFFFFFFFE00


def read_qcow2_clusters(image):
    """Return {guest cluster index: cluster data} for the allocated
    clusters of a qcow2 image (without external data file)"""
    magic, version = struct.unpack_from(">4sI", image, 0)
    assert magic == b"QFI\xfb" and version == 3
    (cluster_bits,) = struct.unpack_from(">I", image, 20)
    (l1_size,) = struct.unpack_from(">I", image, 36)
    (l1_table_offset,) = struct.unpack_from(">Q", image, 40)
    cluster_size = 1 << cluster_bits
    l2_entries = cluster_size // 8

    clusters = {}
    for l1_idx in range(l1_size):
        (l1_entry,) = struct.unpack_from(">Q", image, l1_table_offset + l1_idx * 8)
        l2_table_offset = l1_entry & L2_OFFSET_MASK
        if l2_table_offset == 0:
            continue
        for l2_idx in range(l2_entries):
            (l2_entry,) = struct.unpack_from(">Q", image, l2_table_offset + l2_idx * 8)
            data_offset = l2_entry & L2_OFFSET_MASK
            if data_offset == 0:
                continue
            clusters[l1_idx * l2_entries + l2_idx] = image[data_offset:data_offset + cluster_size]
    return clusters


def map_entry(start, length, data):
    """An entry of the output of "qemu-img map --output=json" """
    return {"start": start, "length": length, "depth": 0, "present": data,
            "zero": not data, "data": data, "compressed": False}


class Qcow2ToStdoutTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.tmpdir.cleanup)

    def write_file(self, name, content):
        path = os.path.join(self.tmpdir.name, name)
        with open(path, "wb") as f:
            f.write(content)
        return path

    def json_fd(self, name, obj):
        """Return a file descriptor to read obj as JSON from, the way xapi
        passes the output of qemu-img to qcow2-to-stdout"""
        path = self.write_file(name, json.dumps(obj).encode())
        return str(os.open(path, os.O_RDONLY))

    def export(self, input_data, input_map, input_info,
               diff_data=None, diff_map=None, diff_info=None):
        """Run qcow2-to-stdout and return the allocated clusters of the
        resulting image"""
        argv = ["qcow2-to-stdout.py", self.write_file("input.raw", input_data),
                "--json-header-map", self.json_fd("map.json", input_map),
                "--json-header-info", self.json_fd("info.json", input_info)]
        if diff_data is not None:
            argv += ["--diff", self.write_file("diff.raw", diff_data),
                     "--json-header-diff-map", self.json_fd("diff-map.json", diff_map),
                     "--json-header-diff-info", self.json_fd("diff-info.json", diff_info)]

        stdout = io.TextIOWrapper(io.BytesIO())
        with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdout", stdout):
            qcow2_to_stdout.main()
        return read_qcow2_clusters(stdout.buffer.getvalue())

    def assert_clusters(self, clusters, expected_indexes, data):
        """Check that exactly the expected clusters are allocated, and
        that they hold the data at the same place in data"""
        self.assertEqual(sorted(clusters), sorted(expected_indexes))
        for idx in expected_indexes:
            expected = data[idx * CLUSTER_SIZE:(idx + 1) * CLUSTER_SIZE]
            self.assertEqual(clusters[idx], expected, f"cluster {idx}")


class TestQemuImgMapRanges(Qcow2ToStdoutTestCase):
    """The ranges of "qemu-img map" must be rounded outwards to clusters"""

    @staticmethod
    def image(size, writes):
        data = bytearray(size)
        for start, length, byte in writes:
            data[start:start + length] = bytes([byte]) * length
        return bytes(data)

    def test_range_within_a_cluster(self):
        # With subclusters, qemu-img map reports ranges smaller than a
        # cluster: [4096, 8192) used to become the empty interval [0, -1]
        size = 4 * CLUSTER_SIZE
        data = self.image(size, [(4096, 4096, 0xAA)])
        input_map = [map_entry(0, 4096, False),
                     map_entry(4096, 4096, True),
                     map_entry(8192, size - 8192, False)]
        info = {"virtual-size": size, "cluster-size": CLUSTER_SIZE}

        clusters = self.export(data, input_map, info)
        self.assert_clusters(clusters, [0], data)

    def test_range_across_a_cluster_boundary(self):
        # [61440, 69632) covers the end of cluster 0 and the start of
        # cluster 1: rounding the end down used to lose cluster 1
        size = 4 * CLUSTER_SIZE
        data = self.image(size, [(61440, 8192, 0xBB)])
        input_map = [map_entry(0, 61440, False),
                     map_entry(61440, 8192, True),
                     map_entry(69632, size - 69632, False)]
        info = {"virtual-size": size, "cluster-size": CLUSTER_SIZE}

        clusters = self.export(data, input_map, info)
        self.assert_clusters(clusters, [0, 1], data)

    def test_ranges_merged(self):
        # Two ranges in the same cluster give a single cluster
        size = 4 * CLUSTER_SIZE
        data = self.image(size, [(4096, 4096, 0xCC), (16384, 4096, 0xDD)])
        input_map = [map_entry(0, 4096, False),
                     map_entry(4096, 4096, True),
                     map_entry(8192, 8192, False),
                     map_entry(16384, 4096, True),
                     map_entry(20480, size - 20480, False)]
        info = {"virtual-size": size, "cluster-size": CLUSTER_SIZE}

        clusters = self.export(data, input_map, info)
        self.assert_clusters(clusters, [0], data)

    def test_different_input_cluster_size(self):
        # An input image with 128K clusters can be exported with 64K ones
        size = 8 * CLUSTER_SIZE
        data = self.image(size, [(2 * CLUSTER_SIZE, 2 * CLUSTER_SIZE, 0xEE)])
        input_map = [map_entry(0, 2 * CLUSTER_SIZE, False),
                     map_entry(2 * CLUSTER_SIZE, 2 * CLUSTER_SIZE, True),
                     map_entry(4 * CLUSTER_SIZE, size - 4 * CLUSTER_SIZE, False)]
        info = {"virtual-size": size, "cluster-size": 2 * CLUSTER_SIZE}

        clusters = self.export(data, input_map, info)
        self.assert_clusters(clusters, [2, 3], data)


class TestInterval(unittest.TestCase):
    """A cluster found in an Interval must be removed from it"""

    def test_remove_from_the_middle(self):
        intervals = qcow2_to_stdout.Interval([[0, 4]])
        self.assertIn(2, intervals)
        self.assertEqual(list(intervals), [[0, 1], [3, 4]])
        # Already removed
        self.assertNotIn(2, intervals)

    def test_remove_from_the_edges(self):
        intervals = qcow2_to_stdout.Interval([[0, 4], [6, 6]])
        self.assertIn(0, intervals)
        self.assertIn(4, intervals)
        self.assertIn(6, intervals)
        self.assertEqual(list(intervals), [[1, 3]])

    def test_not_contained(self):
        intervals = qcow2_to_stdout.Interval([[2, 3], [6, 8]])
        for cluster in (0, 4, 5, 9):
            self.assertNotIn(cluster, intervals)
        self.assertEqual(list(intervals), [[2, 3], [6, 8]])


class TestDiffExport(Qcow2ToStdoutTestCase):
    """With --diff only the clusters that differ are exported"""

    def test_unchanged_cluster_in_the_middle(self):
        # The diff file has data in clusters 0-4, the input only in
        # cluster 2, with the same content. Looking up cluster 2 splits
        # the interval [0, 4] of the diff file: it used to stay in it,
        # and was then exported with the clusters missing from the input.
        size = 5 * CLUSTER_SIZE
        diff_data = b"\x11" * size
        data = bytes(2 * CLUSTER_SIZE) + b"\x11" * CLUSTER_SIZE + bytes(2 * CLUSTER_SIZE)
        input_map = [map_entry(0, 2 * CLUSTER_SIZE, False),
                     map_entry(2 * CLUSTER_SIZE, CLUSTER_SIZE, True),
                     map_entry(3 * CLUSTER_SIZE, 2 * CLUSTER_SIZE, False)]
        diff_map = [map_entry(0, size, True)]
        info = {"virtual-size": size, "cluster-size": CLUSTER_SIZE}

        clusters = self.export(data, input_map, info, diff_data, diff_map, info)
        # Clusters 0, 1, 3 and 4 are now zero, cluster 2 is unchanged
        self.assert_clusters(clusters, [0, 1, 3, 4], data)


if __name__ == "__main__":
    unittest.main()
