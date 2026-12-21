"""Read the documented ADS. (1, 1) SDA geometry variant."""

from dataclasses import dataclass
import math
import struct
from uuid import UUID

import numpy as np

from .. import quicklz


VERTEX_LAYOUT = np.dtype([
    ('position', '<f4', 3),
    ('normal', 'u1', 4),
    ('uv', '<f2', 2),
])


def guid(identifier):
    return str(UUID(bytes=identifier[::-1]))


class Reader:
    def __init__(self, data, offset=0):
        self.data = memoryview(data)
        self.offset = offset

    def take(self, size):
        end = self.offset + size
        if not 0 <= self.offset <= end <= len(self.data):
            raise ValueError(f'SDA read outside buffer at byte {self.offset:#x}')
        result = self.data[self.offset:end]
        self.offset = end
        return result

    def unpack(self, layout):
        return struct.unpack(layout, self.take(struct.calcsize(layout)))

    def count(self, minimum_record_size):
        count, = self.unpack('<Q')
        if count > (len(self.data) - self.offset) // minimum_record_size:
            raise ValueError(f'SDA table exceeds buffer at byte {self.offset:#x}')
        return count


@dataclass
class MaterialRange:
    material_id: bytes
    first_triangle: int
    triangle_count: int


@dataclass
class Mesh:
    positions: np.ndarray
    normals: np.ndarray
    texcoords: np.ndarray
    triangles: np.ndarray
    edges: np.ndarray
    materials: list


@dataclass
class Instance:
    identifier: bytes
    scale: tuple
    angle: float
    translation: tuple


@dataclass
class Prototype:
    identifier: bytes
    meshes: list
    instances: list


@dataclass
class Material:
    shading_fields: tuple
    flags: int
    texture_angle: float
    texture_id: bytes


@dataclass
class Scene:
    prototypes: list
    materials: dict


def _decompress_stream(data, sizes, block_size):
    if not block_size or block_size > 4096:
        raise ValueError(f'Unsupported SDA decoded block size {block_size}')
    reader = Reader(data)
    result = bytearray()
    for i, size in enumerate(sizes):
        block = reader.take(size)
        if not block:
            raise ValueError('Empty QuickLZ block')
        flags = block[0]
        if flags & 0xFC != 0x4C:
            raise ValueError(f'Unsupported QuickLZ block flags {flags:#x}')
        header_size = 9 if flags & 2 else 3
        if size < header_size:
            raise ValueError('Truncated QuickLZ header')
        stored_size, decoded_size = struct.unpack_from('<II' if flags & 2 else '<BB', block, 1)
        if stored_size != size or not 0 < decoded_size <= block_size:
            raise ValueError('QuickLZ block sizes do not match SDA framing')
        if i + 1 < len(sizes) and decoded_size != block_size:
            raise ValueError('Short QuickLZ block before the end of the stream')

        if flags & 1:
            try:
                payload = quicklz.decompress(bytes(block))
            except (ValueError, SystemError) as error:
                raise ValueError(f'Could not decode QuickLZ block {i}') from error
        else:
            payload = block[header_size:]
        if len(payload) != decoded_size:
            raise ValueError('QuickLZ decoded size does not match the header')
        result.extend(payload)
    return result


def _read_streams(reader, directory_offset):
    streams = {}
    ranges = []
    for _ in range(reader.count(33)):
        identifier, kind, offset, length = reader.unpack('<16sBQQ')
        if identifier in streams or offset < 16 or offset + length > directory_offset:
            raise ValueError('Invalid or duplicate SDA stream')
        data = reader.data[offset:offset + length]
        ranges.append((offset, offset + length))
        if kind == 2:
            codec, block_size = reader.unpack('<BQ')
            count = reader.count(4)
            sizes = [size for size, in struct.iter_unpack('<I', reader.take(count * 4))]
            if codec != 2 or not sizes or sum(sizes) != length:
                raise ValueError('Unsupported or invalid SDA blocked stream')
            data = _decompress_stream(data, sizes, block_size)
        elif kind != 0:
            raise ValueError(f'Unsupported SDA stream kind {kind}')
        streams[identifier] = (kind, data)

    ranges.sort()
    if any(end > start for (_, end), (start, _) in zip(ranges, ranges[1:])):
        raise ValueError('Overlapping SDA streams')
    return streams


def _read_mesh(reader, streams):
    ranges = []
    end = 0
    for _ in range(reader.count(24)):
        material, first, count = reader.unpack('<16sII')
        if first != end or not count:
            raise ValueError('SDA material ranges must cover consecutive triangles')
        ranges.append(MaterialRange(material, first, count))
        end += count

    _, layout, vertex_count, triangle_count, edge_count, stream_id, offset = reader.unpack(
        '<16sBIII16sQ'
    )
    if layout != 0x10 or not 0 < vertex_count <= 65536:
        raise ValueError(f'Unsupported SDA vertex layout or count ({layout:#x}, {vertex_count})')
    if end != triangle_count:
        raise ValueError('SDA material ranges do not cover the triangle array')
    if stream_id not in streams:
        raise ValueError('Missing SDA mesh stream')

    mesh_reader = Reader(streams[stream_id][1], offset)
    vertex_data = mesh_reader.take(vertex_count * VERTEX_LAYOUT.itemsize)
    vertices = np.frombuffer(vertex_data, dtype=VERTEX_LAYOUT)
    triangles = np.frombuffer(mesh_reader.take(triangle_count * 6), dtype='<u2').reshape(-1, 3)
    edges = np.frombuffer(mesh_reader.take(edge_count * 4), dtype='<u2').reshape(-1, 2)
    if (triangles.size and triangles.max() >= vertex_count) or (
        edges.size and edges.max() >= vertex_count
    ):
        raise ValueError('SDA mesh index exceeds vertex count')

    positions = np.ascontiguousarray(vertices['position'])
    texcoords = vertices['uv'].astype('<f4')
    normals = vertices['normal'][:, :3].astype('<f4') / 127.5 - 1
    lengths = np.linalg.norm(normals, axis=1)
    if not np.isfinite(positions).all() or not np.isfinite(texcoords).all():
        raise ValueError('Non-finite SDA vertex attribute')
    normals /= lengths[:, None]
    return Mesh(positions, normals, texcoords, triangles, edges, ranges)


def _read_prototype(reader, streams):
    identifier, = reader.unpack('<16s')
    reader.take(28)
    meshes = [_read_mesh(reader, streams) for _ in range(reader.count(61))]
    instances = []
    for _ in range(reader.count(60)):
        key, sx, sy, sz, angle, extra1, extra2, x, y, z, extra3, flags = reader.unpack(
            '<16s10fI'
        )
        values = (sx, sy, sz, angle, extra1, extra2, x, y, z, extra3)
        if not all(map(math.isfinite, values)) or min(sx, sy, sz) <= 0:
            raise ValueError('Unsupported SDA instance scale or non-finite transform')
        if max(abs(extra1), abs(extra2), abs(extra3)) > 1e-6 or flags:
            raise ValueError('Unsupported SDA instance transform fields')
        instances.append(Instance(key, (sx, sy, sz), angle, (x, y, z)))
    if any(reader.take(8)):
        raise ValueError('Unsupported nonzero SDA prototype tail')
    return Prototype(identifier, meshes, instances)


def read(data):
    """Return decoded geometry, material ranges, and instances from SDA bytes."""
    header = Reader(data)
    magic, major, minor, directory_offset = header.unpack('<4sHHQ')
    if magic != b'ADS.' or (major, minor) != (1, 1):
        raise ValueError('Expected an ADS. SDA file with header fields (1, 1)')
    if not 16 <= directory_offset <= len(data) - 8:
        raise ValueError('Invalid SDA directory offset')
    reader = Reader(data, directory_offset)
    streams = _read_streams(reader, directory_offset)
    prototypes = [_read_prototype(reader, streams) for _ in range(reader.count(68))]

    texture_ids = set()
    for _ in range(reader.count(70)):
        identifier, _, width, height, size, _, stream, offset = reader.unpack('<16s4sIII14s16sQ')
        if identifier in texture_ids or not width or not height or not size:
            raise ValueError('Invalid or duplicate SDA texture')
        if stream not in streams or offset + size > len(streams[stream][1]):
            raise ValueError('SDA texture exceeds its stream')
        texture_ids.add(identifier)

    materials = {}
    for _ in range(reader.count(94)):
        identifier, *fields, flags, has_texture, angle, texture = reader.unpack('<16s14fBBf16s')
        if identifier in materials or not all(map(math.isfinite, fields + [angle])):
            raise ValueError('Invalid or duplicate SDA material')
        if has_texture not in (0, 1) or bool(has_texture) != any(texture):
            raise ValueError('Invalid SDA material texture flag')
        if has_texture and texture not in texture_ids:
            raise ValueError('Missing SDA material texture')
        materials[identifier] = Material(tuple(fields), flags, angle, texture)
    if reader.unpack('<Q') != (0,) or reader.offset != len(reader.data):
        raise ValueError('Unsupported SDA directory tail')
    for prototype in prototypes:
        for mesh in prototype.meshes:
            if any(item.material_id not in materials for item in mesh.materials):
                raise ValueError('Missing SDA mesh material')

    return Scene(prototypes, materials)
