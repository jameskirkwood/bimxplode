"""Exercise the SDA reader with a synthetic scene independent of any BIMx export."""

from io import BytesIO
import json
import struct
import unittest

from bimxplode.codec import sda
from bimxplode.sda2gltf import build, _write


def make_sda(last_triangle_index=2):
    stream, layout, material, prototype, first, second = (
        bytes([value]) * 16 for value in range(1, 7)
    )
    vertices = b''.join(
        struct.pack('<3f4B2e', x, y, 0, 128, 128, 255, 0, x, y)
        for x, y in ((0, 0), (1, 0), (0, 1))
    )
    mesh_data = vertices + struct.pack('<5H', 0, 1, last_triangle_index, 0, 1)
    # A short-header, level-3 QuickLZ stored block.
    block = bytes((0x4C, len(mesh_data) + 3, len(mesh_data))) + mesh_data
    directory = struct.pack('<Q16sBQQBQQI', 1, stream, 2, 16, len(block), 2,
                            4096, 1, len(block))
    directory += struct.pack('<Q16s6fIQ', 1, prototype, 0, 0, 0, 1, 1, 0, 0, 1)
    directory += struct.pack('<Q16sII', 1, material, 0, 1)
    directory += struct.pack('<16sBIII16sQ', layout, 0x10, 3, 1, 1, stream, 0)
    directory += struct.pack('<Q', 2)
    for identifier, angle, x in ((first, 0, 0), (second, 1.57079632679, 10)):
        directory += struct.pack('<16s10fI', identifier, 1, 1, 1, angle, 0, 0, x,
                                 0, 0, 0, 0)
    directory += struct.pack('<3Q', 0, 0, 1)
    directory += struct.pack('<16s14fBBf16s', material, 1, 0, 0, *([0] * 11),
                             0, 0, 0, bytes(16))
    directory += bytes(8)
    return struct.pack('<4sHHQ', b'ADS.', 1, 1, 16 + len(block)) + block + directory


class SdaExportTest(unittest.TestCase):
    def test_instanced_mesh_with_edges_in_glb(self):
        scene = sda.read(make_sda())
        self.assertEqual(scene.prototypes[0].meshes[0].triangles.tolist(), [[0, 1, 2]])
        document, binary = build(scene, include_edges=True)
        self.assertEqual(len(document['meshes']), 1)
        self.assertEqual([node['mesh'] for node in document['nodes'][1:]], [0, 0])
        self.assertEqual(document['nodes'][2]['translation'], (10, 0, 0))
        triangles, edges = document['meshes'][0]['primitives']
        self.assertEqual((triangles['mode'], edges['mode']), (4, 1))

        output = BytesIO()
        _write(output, document, binary, '.glb')
        data = output.getvalue()
        self.assertEqual(struct.unpack_from('<4sII', data), (b'glTF', 2, len(data)))
        size, tag = struct.unpack_from('<I4s', data, 12)
        self.assertEqual(tag, b'JSON')
        self.assertEqual(json.loads(data[20:20 + size])['buffers'][0]['byteLength'],
                         len(binary))

    def test_invalid_index_and_truncated_directory(self):
        with self.assertRaisesRegex(ValueError, 'index exceeds vertex count'):
            sda.read(make_sda(last_triangle_index=3))
        with self.assertRaisesRegex(ValueError, 'outside buffer'):
            sda.read(make_sda()[:-1])


if __name__ == '__main__':
    unittest.main()
