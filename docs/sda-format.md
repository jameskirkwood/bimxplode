# BIMx SDA format specification

This is a reverse-engineered specification for the BIMx SDA variant with header field pair `(1, 1)`. It describes the stream directory, mesh and instance tables, material assignments, and texture container. Fields marked unknown or provisional need additional format evidence. Other SDA variants may use different layouts.

## Reading the format

The SDA combines a directory, binary geometry, and rendering data. Start at the directory, follow its references to the streams, decode the geometry, and place each mesh in the world using its instances.

```mermaid
flowchart LR
    A["SDA header"] --> B["Directory"]
    B --> C["Stream descriptions"]
    B --> D["Prototypes and instances"]
    B --> E["Materials and textures"]
    C --> F["Decoded vertex and index buffers"]
    D --> F
    D --> E
    F --> G["Scene geometry"]
    D --> G
    E --> G
```

## 1. Binary conventions

- Integers and IEEE 754 floats are little-endian. Records are packed without implicit alignment.
- `u8`, `u16`, `u32`, `u64`, `f16`, and `f32` give the stored widths. Counts and byte offsets use different widths depending on the record.
- IDs occupy 16 bytes. Compare those bytes directly for internal references. For GUID-named MDP members, reverse all 16 bytes before formatting the result as a UUID.
- Stream-directory offsets are relative to the beginning of the SDA file. Mesh buffer offsets are relative to the **decoded geometry stream**. Texture body offsets are relative to the raw texture stream. Mip offsets are relative to their texture body.
- Model coordinates are in metres with Z up. The original XY values can be hundreds of metres from the project origin.

## 2. BIMx container and SDA header

An SDA can be read directly or extracted from a BIMx BXPK archive. The BXPK trailer occupies the final 16 bytes. It stores a `u32` entry count, a `u32` index byte count, a `u32` format field observed as 1, and the ASCII marker `KPXB`. The index immediately precedes the trailer. Each entry begins with a `u32` filename length and that many filename bytes. The fixed tail is `u64` metadata, `u64` member length, `u64` member offset, and 40 ASCII digest characters. A hyper-model can contain SDA geometry and a matching MDP archive. The MDP contains XML metadata, including the 3D view and elements referenced by instance IDs. See the [BXPK notes](../README.md#-bxpk) for the outer archive.

| SDA offset | Type | Field |
|---|---|---|
| `0x00` | 4 bytes | ASCII `ADS.`, hex `41 44 53 2e` |
| `0x04` | `u16` | Observed 1. Meaning unverified. |
| `0x06` | `u16` | Observed 1. Meaning unverified. |
| `0x08` | `u64` | Offset of the SDA directory |

Data streams lie between the 16-byte header and the directory. Read the directory before seeking into the payload.

The file stores the directory after the payload. This diagram shows a possible arrangement with a raw texture stream and a blocked geometry stream. Stream order and lengths are determined by the directory.

```mermaid
flowchart TB
    subgraph File["SDA file — increasing byte offsets"]
        direction TB
        H["Header · 16 bytes<br/>magic | 1 | 1 | directoryOffset"]
        T["Raw texture stream"]
        G["Blocked geometry stream"]
        D["Directory"]
        H --- T --- G --- D
    end
    H -. "directoryOffset (absolute)" .-> D
    D -. "raw stream offset and length" .-> T
    D -. "blocked stream offset and length" .-> G
```

The solid lines indicate consecutive regions in this illustrative layout. The dashed arrows indicate stored offsets or explicit references.


## 3. Stream directory

At the directory offset, read a `u64` stream count. Each entry starts with `id[16]` followed by a `u8` kind. The following stream kinds are documented.

| Kind | Fields following the kind byte |
|---|---|
| 0, raw | `u64 fileOffset`, `u64 byteLength` |
| 2, blocked | `u64 fileOffset`, `u64 storedByteLength`, `u8 codec`, `u64 decodedBlockSize`, `u64 blockCount`, then `u32 storedBlockSize[blockCount]` |

Raw streams contain texture bodies. Blocked streams can contain geometry. The blocked geometry codec described here is 2. Block offsets are the stream start plus the cumulative stored block sizes. The sizes include each block's header. Concatenate the decoded blocks in table order. Geometry ranges can start inside a decoded block and cross block boundaries.

The four tables after the stream descriptors are in this order.

1. `u64 prototypeCount` and variable-size prototype records.
2. `u64 textureCount` and 70-byte texture records.
3. `u64 materialCount` and 94-byte material records.
4. An eight-byte zero-valued tail after the materials. Its meaning is unverified.

The directory is a sequence of counted tables. Read each table's count before reading its records and advancing to the next table.

```mermaid
flowchart TB
    D["directoryOffset"]
    S["u64 streamCount<br/>stream descriptors"]
    P["u64 prototypeCount<br/>variable-size prototypes"]
    T["u64 textureCount<br/>70-byte texture records"]
    M["u64 materialCount<br/>94-byte material records"]
    Z["8-byte tail"]
    D --> S --> P --> T --> M --> Z
```

An unrecognized stream kind or codec should produce an unsupported-format error.

### 3.1 QuickLZ blocks

Codec 2 uses independent QuickLZ level-3 blocks. A stream may contain compressed and stored blocks. Use the directory's decoded block size as the maximum block output length. The final block may decode to fewer bytes.

The block size table describes the length of each stored block. It allows blocks to be located independently. Geometry is addressed in the concatenated decoded bytes, even when a mesh straddles a block boundary.

```mermaid
flowchart TB
    subgraph Stored["Stored geometry stream"]
        direction LR
        B0["Block 0<br/>QuickLZ header + payload"] --- B1["Block 1<br/>QuickLZ header + payload"] --- B2["Block 2<br/>QuickLZ header + payload"]
    end
    B0 --> R0["Decoded block 0"]
    B1 --> R1["Decoded block 1"]
    B2 --> R2["Decoded block 2"]
    subgraph Decoded["Concatenated geometry stream"]
        direction LR
        R0 --- R1 --- R2
    end
    M["Mesh byte offset and counts"] --> R0
    M --> R1
```


The first byte is the QuickLZ flags byte. Bit 0 marks a compressed payload. Bit 1 selects a 9-byte header in place of the 3-byte header. Bits 2–3 encode level 3. The next two fields are stored size including the header and decoded size. They are `u32` with the long header or `u8` with the short header. Observed flag bytes are `0x4f` for compressed and `0x4e` for stored.

When compressed, a little-endian 32-bit control word supplies token bits from the least significant end. An implicit initial control value of 1 causes a control-word read. Shift after each token, and read the next word when its sentinel shifts down to 1. A clear token bit copies a literal byte. A set bit copies from the already produced output. If `q` is the token prefix read as a little-endian integer, apply these cases in order.

| Condition | Token bytes | Back distance | Copy length |
|---|---:|---|---|
| `q & 3 == 0` | 1 | `(q & 255) >> 2` | 3 |
| `q & 2 == 0` | 2 | `(q & 65535) >> 2` | 3 |
| `q & 1 == 0` | 2 | `(q & 65535) >> 6` | `((q >> 2) & 15) + 3` |
| `q & 127 != 3` | 3 | `(q >> 7) & 131071` | `((q >> 2) & 31) + 2` |
| Otherwise | 4 | `q >> 15` | `((q >> 7) & 255) + 3` |

Overlapping copies repeat bytes as they are written. Stop at the block's declared decoded size. For stored blocks, copy the payload after the header. Check block boundaries, positive back distances, and exact decoded byte counts.

## 4. Prototypes and instances

A prototype owns geometry. Each instance refers to its parent prototype implicitly by being listed inside it.

Think of a prototype as a reusable object, such as a chair. Two instances can refer to the same prototype geometry while giving it different positions and rotations. The example uses fictional objects and identifiers.

```mermaid
flowchart LR
    P["Chair prototype"]
    P --> M["Mesh section"]
    M --> V["Vertex and index data"]
    M --> A["Material ranges"]
    P --> I1["Instance A<br/>translation (0, 0, 0)"]
    P --> I2["Instance B<br/>translation (2, 0, 0)<br/>rotation Z = 90°"]
    I1 --> O1["Chair at position A"]
    I2 --> O2["Chair at position B"]
    V -. "same mesh" .-> O1
    V -. "same mesh" .-> O2
```


| Prototype offset | Type | Field |
|---|---|---|
| 0 | ID | Prototype ID |
| 16 | `f32[3]` | Prototype-space AABB minimum XYZ |
| 28 | `f32[3]` | Prototype-space AABB maximum XYZ |
| 40 | `u32` | Unknown, observed 0 |
| 44 | `u64` | Mesh section count |
| 52 | variable | Mesh sections |
| after sections | `u64` | Instance count |
| after count | `Instance[instanceCount]` | 60 bytes per instance |
| after instances | 8 bytes | Unknown tail, observed as zero |

### 4.1 Mesh section

A mesh section begins with a `u64` material-range count, followed by that many 24-byte material ranges. Each range contains a material ID, a `u32 firstTriangle` and a `u32 triangleCount`. Values are in **triangles**, so multiply by three to select the corresponding scalar index range. Material ranges tile the triangle array in order without overlaps or gaps.

After the material ranges comes this fixed 53-byte mesh descriptor. Its offsets are relative to its own start.

| Offset | Type | Field |
|---|---|---|
| 0 | ID | Opaque vertex layout ID |
| 16 | `u8` | Layout byte `0x10` for the geometry below |
| 17 | `u32` | Vertex count |
| 21 | `u32` | Triangle count |
| 25 | `u32` | Edge segment count |
| 29 | ID | Geometry stream ID, referencing the stream directory |
| 45 | `u64` | Byte offset in the decoded geometry stream |

The layout byte `0x10` identifies the observed layout, whose vertex stride is 20 bytes.

A mesh descriptor joins two kinds of information. Its material ranges select consecutive triangles while its stream ID and offset locate the binary data.

```mermaid
flowchart LR
    MS["Mesh section"]
    MS --> R["Material ranges"]
    R --> MR["Material record ID"]
    MS --> D["Mesh descriptor"]
    D --> SI["Geometry stream ID"]
    D --> BO["Decoded byte offset"]
    SI --> GS["Decoded geometry stream"]
    BO --> GS
    GS --> V["Vertices"]
    GS --> T["Triangle indices"]
    GS --> E["Edge indices"]
    R -. "firstTriangle × 3" .-> T
```


### 4.2 Instance record

| Offset | Type | Field |
|---|---|---|
| 0 | ID | Instance or element ID. It maps to an MDP XML member by reversing the bytes. |
| 16 | `f32[3]` | Scale XYZ |
| 28 | `f32` | Rotation about Z in radians |
| 32 | `f32[2]` | Additional transform fields, observed as approximately zero |
| 40 | `f32[3]` | Translation XYZ |
| 52 | `f32` | Unknown, observed as zero |
| 56 | `u32` | Unknown, observed as zero |

Use `worldPosition = Rz(angle) * (scale ⊙ position) + translation`, with the usual right-handed positive Z rotation on column vectors. The 3D XML `ModelBoundingBox` can be used to validate the transformed extents. Some prototypes already contain positions far from the origin. Apply the full transform even when orientation or translation looks small. The semantics of the extra transform fields and handling of materially non-unit or negative scales require additional fixtures.

## 5. Geometry buffers

Each mesh offset points to the following contiguous arrays. The mesh counts determine all boundaries.

| Array | Start relative to mesh offset | Byte length |
|---|---:|---:|
| Vertices | `0` | `20 * vertexCount` |
| Triangle indices | `20 * vertexCount` | `6 * triangleCount` |
| Edge indices | `20 * vertexCount + 6 * triangleCount` | `4 * edgeCount` |

Triangle indices are triples of little-endian `u16`. Edge indices are pairs of little-endian `u16`. Both index the mesh's local vertex array starting at zero. The edge list is separate from the triangles and can be exported as a separate optional line primitive. There are degenerate entries in the source.

| Vertex offset | Type | Field |
|---|---|---|
| 0 | `f32[3]` | Position XYZ in metres |
| 12 | `u8[3]` | Normal XYZ, each component biased to an unsigned byte |
| 15 | `u8` | Observed as zero |
| 16 | `f16[2]` | UV pair, IEEE half floats |

Decode normals with `normalize(2 * normalBytes / 255 - 1)`. Source winding generally agrees with the stored normals. UVs can lie outside [0, 1], consistent with tiling. Texture V origin and the exact rotation/pivot rule still need an image comparison.

For a synthetic mesh with 24 vertices, 12 triangles, and 12 edge segments, the arrays begin at relative offsets 0, 480, and 552. The mesh occupies 600 bytes. A material range covering triangles 2 through 9 inclusive starts at scalar index 6 and contains 24 indices.

```mermaid
flowchart LR
    subgraph Batch["Synthetic mesh buffer · 600 bytes"]
        direction LR
        V["0–479<br/>24 vertices × 20 bytes"] --- T["480–551<br/>12 triangles × 6 bytes"] --- E["552–599<br/>12 edges × 4 bytes"]
    end
    T -. "three u16 indices per triangle" .-> V
    E -. "two u16 indices per edge" .-> V
```

The vertex itself is a tightly packed 20-byte record. All offsets below are relative to the beginning of that vertex.

```mermaid
flowchart LR
    subgraph Vertex["One vertex · 20 bytes"]
        direction LR
        X["0–3<br/>X · f32"] --- Y["4–7<br/>Y · f32"] --- Z["8–11<br/>Z · f32"] --- N["12–14<br/>Normal XYZ · 3 × u8"] --- P["15<br/>u8"] --- U["16–17<br/>U · f16"] --- W["18–19<br/>V · f16"]
    end
```


## 6. Materials and textures

### 6.1 Material record, 94 bytes

The record boundaries, IDs, numeric widths, and texture linkage are verified. The descriptive names of the shading parameters below are provisional.

| Offset | Type | Field |
|---|---|---|
| 0 | ID | Material ID, referenced by mesh material ranges |
| 16 | `f32[3]` | Primary RGB candidate for a first-pass base color. Color space unverified. |
| 28 | `f32[3]` | Secondary RGB, likely specular |
| 40 | `f32[3]` | Secondary RGB, likely ambient or scaled diffuse |
| 52 | `f32[3]` | Secondary RGB, likely emission |
| 64 | `f32` | Transparency candidate |
| 68 | `f32` | Gloss or shininess candidate |
| 72 | `u8` | Unknown flag. Values 0 and 1 observed. |
| 73 | `u8` | Texture-present flag |
| 74 | `f32` | Texture angle candidate. Values include 0 and pi/2. |
| 78 | ID | Texture ID, all zero if no texture |

Material and nonzero texture references resolve by ID.

### 6.2 Texture record, 70 bytes

| Offset | Type | Field |
|---|---|---|
| 0 | ID | Texture ID |
| 16 | 4 bytes | Type or flags. Groups `00 02 02 00` and `00 03 03 00` observed. |
| 20 | `u32` | Base width |
| 24 | `u32` | Base height |
| 28 | `u32` | Texture body byte length |
| 32 | 14 bytes | Unknown |
| 46 | ID | Raw stream ID |
| 62 | `u64` | Body byte offset relative to the raw stream |

Each texture body starts with a 77-byte header and contains the full mip chain to 1 × 1. The observed header fields begin with `u32 0x00134273`, `u16 headerLength` with value 77, an unknown `u16`, a `u32` length satisfying `headerLength + length == bodyLength`, and a further unclassified `u32`. The remaining header bytes are unclassified.

Immediately after the body header, read the 23-byte mip records. The full chain has `bit_length(max(width, height))` entries. The mip entries and their block ranges are contiguous. Each dimension halves with a floor of one texel.

| Mip record offset | Type | Field |
|---|---|---|
| 0 | 3 bytes | Observed zero |
| 3 | `u8` | Mip level, starting at zero |
| 4 | `u8` | Observed zero |
| 5 | `u16` | Width in texels |
| 7 | `u16` | Height in texels |
| 9 | `u16` | Blocks across |
| 11 | `u16` | Blocks down |
| 13 | `u32` | Mip byte offset relative to texture body |
| 17 | `u32` | Mip byte length |
| 21 | `u16` | Unknown per-mip field |

A texture record selects a body in the raw stream. Each mip record locates a separate resolution of that texture within the body.

```mermaid
flowchart LR
    M["Material record"] --> T["Texture ID and record"]
    T --> S["Raw stream ID + body offset"]
    S --> H["Body header · 77 bytes"]
    H --> MI["Mip directory · 23 bytes per record"]
    MI --> L0["Level 0 · base resolution"]
    MI --> L1["Level 1 · half resolution"]
    MI --> LN["Final level · 1 × 1"]
```

Block dimensions are `ceil(width/4)` by `ceil(height/4)`, with 16 bytes per block. This establishes the texture container and block boundaries. It does not uniquely identify a pixel codec. Trial decodes using BC3 and BC7 did not produce coherent texture images. A converter can export approximation colors while the correct block codec is confirmed.

## 7. glTF 2.0 implementation notes

1. **Read by the directory.** Build a stream-ID lookup, decode each geometry stream once, and validate every referenced byte range before allocating or reading.
2. **Export one mesh per prototype.** Split triangle primitives by the material ranges. Use `TRIANGLES` mode (4) and `UNSIGNED_SHORT` (5123) index accessors. Use a separate `LINES` mode (1) primitive if preserving edges. Unpack each attribute into a legal glTF accessor, expand the UVs to float32, and write `POSITION.min` and `POSITION.max`. Align glTF buffer views and attributes as required. [glTF binary data and geometry](https://registry.khronos.org/glTF/specs/2.0/glTF-2.0.html#binary-data-storage)
3. **Preserve instances.** Create one glTF node per SDA instance, referencing the shared prototype mesh. Convert Z-up to glTF Y-up with the proper rotation `(X, Y, Z) -> (X, Z, -Y)`. A single root rotation makes it possible to keep child transforms in SDA axes. If rebasing world coordinates, apply the origin offset after the instance transform and retain the original origin in metadata. [glTF coordinate system and units](https://registry.khronos.org/glTF/specs/2.0/glTF-2.0.html#coordinate-system-and-units)
4. **Preserve identifiers and appearances.** Include decoded GUIDs in node names or `extras` and keep the original material fields in `extras` while the shading mapping is provisional. Base colors can provide an initial approximation. For textured output, decode the SDA mip data and validate UV orientation and material behavior before encoding images in a glTF-supported format. [glTF textures and materials](https://registry.khronos.org/glTF/specs/2.0/glTF-2.0.html#texture-data)
5. **Validate.** Check local index bounds, exact coverage of material triangle ranges, finite vertex attributes, and transformed bounds against `ModelBoundingBox`. Use the synthetic mesh layout above as a buffer-offset check. Run the resulting file through the [Khronos glTF Validator](https://github.com/KhronosGroup/glTF-Validator) and check an actual viewer with an instance that has nonzero rotation.
