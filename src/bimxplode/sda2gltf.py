"""Export the supported SDA scene to glTF 2.0 or GLB."""

from argparse import ArgumentParser
import base64
import json
import math
from pathlib import Path
import struct
import sys
from tempfile import NamedTemporaryFile

import numpy as np

# Direct execution from a source checkout does not set a package context.
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bimxplode.codec import bxpk, sda


class Gltf:
    def __init__(self):
        # A proper rotation preserves handedness when mapping (X, Y, Z) to (X, Z, -Y).
        half_sqrt = math.sqrt(0.5)
        self.document = {
            'asset': {'version': '2.0', 'generator': 'BIMxplode SDA'},
            'scene': 0,
            'scenes': [{'nodes': [0]}],
            'nodes': [{'rotation': [-half_sqrt, 0, 0, half_sqrt], 'children': []}],
            'meshes': [],
            'materials': [],
            'buffers': [],
            'bufferViews': [],
            'accessors': [],
        }
        self.binary = bytearray()

    def add(self, table, record):
        entries = self.document[table]
        index = len(entries)
        entries.append(record)
        return index

    def view(self, data, target):
        self.binary.extend(bytes(-len(self.binary) % 4))
        index = self.add('bufferViews', {
            'buffer': 0,
            'byteOffset': len(self.binary),
            'byteLength': data.nbytes,
            'target': target,
        })
        self.binary.extend(data.tobytes())
        return index

    def attribute(self, data, accessor_type, bounds=False):
        data = np.asarray(data, dtype='<f4')
        record = {
            'bufferView': self.view(data, 34962),
            'componentType': 5126,
            'count': len(data),
            'type': accessor_type,
        }
        if bounds:
            record['min'] = data.min(axis=0).tolist()
            record['max'] = data.max(axis=0).tolist()
        return self.add('accessors', record)

    def index_view(self, indices):
        # glTF reserves the maximum component value for primitive restart.
        if indices.max() == 65535:
            indices = indices.astype('<u4')
        component = 5125 if indices.itemsize == 4 else 5123
        return self.view(indices, 34963), component, indices.itemsize

    def indices(self, view, component, offset, count):
        return self.add('accessors', {
            'bufferView': view,
            'byteOffset': offset,
            'componentType': component,
            'count': count,
            'type': 'SCALAR',
        })


def _materials(gltf, source_materials):
    lookup = {}
    for key, material in source_materials.items():
        name = sda.guid(key)
        color = [max(0.0, min(1.0, value)) for value in material.shading_fields[:3]]
        extras = {
            'sdaMaterialId': name,
            'sdaShadingFields': material.shading_fields,
            'sdaMaterialFlags': material.flags,
        }
        if any(material.texture_id):
            extras['sdaTextureId'] = sda.guid(material.texture_id)
            extras['sdaTextureAngle'] = material.texture_angle
        lookup[key] = gltf.add('materials', {
            'name': name,
            'pbrMetallicRoughness': {
                'baseColorFactor': color + [1.0],
                'metallicFactor': 0.0,
                'roughnessFactor': 1.0,
            },
            'extras': extras,
        })
    return lookup


def _primitives(gltf, mesh, materials, include_edges):
    if not mesh.triangles.size and not (include_edges and mesh.edges.size):
        return
    position = gltf.attribute(mesh.positions, 'VEC3', bounds=True)
    if mesh.triangles.size:
        attributes = {
            'POSITION': position,
            'NORMAL': gltf.attribute(mesh.normals, 'VEC3'),
            'TEXCOORD_0': gltf.attribute(mesh.texcoords, 'VEC2'),
        }
        view, component, width = gltf.index_view(mesh.triangles)
        for group in mesh.materials:
            yield {
                'attributes': attributes,
                'indices': gltf.indices(view, component, 3 * group.first_triangle * width,
                                        3 * group.triangle_count),
                'material': materials[group.material_id],
                'mode': 4,
            }
    if include_edges and mesh.edges.size:
        view, component, _ = gltf.index_view(mesh.edges)
        yield {
            'attributes': {'POSITION': position},
            'indices': gltf.indices(view, component, 0, mesh.edges.size),
            'mode': 1,
        }


def build(scene, include_edges=False):
    """Return a glTF document and its binary buffer."""
    gltf = Gltf()
    materials = _materials(gltf, scene.materials)
    children = gltf.document['nodes'][0]['children']
    for prototype in scene.prototypes:
        if not prototype.instances:
            continue
        primitives = [
            primitive for mesh in prototype.meshes
            for primitive in _primitives(gltf, mesh, materials, include_edges)
        ]
        if not primitives:
            continue
        key = sda.guid(prototype.identifier)
        mesh = gltf.add('meshes', {'name': key, 'primitives': primitives})
        for instance in prototype.instances:
            name = sda.guid(instance.identifier)
            half_angle = instance.angle / 2
            children.append(gltf.add('nodes', {
                'name': name,
                'mesh': mesh,
                'scale': instance.scale,
                'rotation': [0, 0, math.sin(half_angle), math.cos(half_angle)],
                'translation': instance.translation,
                'extras': {'sdaInstanceId': name, 'sdaPrototypeId': key},
            }))
    if not children:
        raise ValueError('SDA scene has no exportable geometry')

    gltf.document['buffers'] = [{'byteLength': len(gltf.binary)}]
    if not materials:
        del gltf.document['materials']
    return gltf.document, gltf.binary


def _write(handle, document, binary, suffix):
    if suffix == '.gltf':
        document['buffers'][0]['uri'] = (
            'data:application/octet-stream;base64,' + base64.b64encode(binary).decode('ascii')
        )
        handle.write(json.dumps(document, indent=2, allow_nan=False).encode('utf-8'))
        return

    encoded = json.dumps(document, separators=(',', ':'), allow_nan=False).encode('utf-8')
    encoded += b' ' * (-len(encoded) % 4)
    padding = bytes(-len(binary) % 4)
    bin_size = len(binary) + len(padding)
    size = 12 + 8 + len(encoded) + 8 + bin_size
    if size > 0xFFFFFFFF:
        raise ValueError('Scene exceeds the GLB container size limit')
    handle.write(struct.pack('<4sII', b'glTF', 2, size))
    handle.write(struct.pack('<I4s', len(encoded), b'JSON'))
    handle.write(encoded)
    handle.write(struct.pack('<I4s', bin_size, b'BIN\0'))
    handle.write(binary)
    handle.write(padding)


class ArchiveMessages:
    def list(self, _):
        pass

    def warn(self, message):
        print(f'sda2gltf: {message}', file=sys.stderr)


def _sda_member(data):
    if data[:4] == b'ADS.':
        return data
    members = [member.data for member in bxpk.extract(ArchiveMessages(), data)
               if member.name.lower().endswith('.sda')]
    if len(members) != 1:
        raise ValueError(f'Expected exactly one SDA member, found {len(members)}')
    return members[0]


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='SDA file or BXPK BIMx with one SDA member')
    parser.add_argument('output', type=Path, help='output .glb or self-contained .gltf')
    parser.add_argument('--edges', action='store_true', help='include SDA edges as line primitives')
    args = parser.parse_args()
    suffix = args.output.suffix.lower()
    if suffix not in ('.glb', '.gltf'):
        parser.error('output must end in .glb or .gltf')
    if args.input.resolve() == args.output.resolve():
        parser.error('input and output must be different files')

    temporary = None
    try:
        scene = sda.read(_sda_member(args.input.read_bytes()))
        document, binary = build(scene, args.edges)
        with NamedTemporaryFile(dir=args.output.parent, delete=False) as handle:
            temporary = Path(handle.name)
            _write(handle, document, binary, suffix)
        temporary.replace(args.output)
    except (OSError, ValueError, struct.error) as error:
        parser.exit(1, f'sda2gltf: {error}\n')
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


if __name__ == '__main__':
    main()
