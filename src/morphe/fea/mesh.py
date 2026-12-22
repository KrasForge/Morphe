"""Reads Gmsh's text format 2.2 with second-order tetrahedra and triangles."""

import math

from morphe.models import StrictModel

TRIANGLE6, TETRAHEDRON10 = 9, 11


class Mesh(StrictModel):
    nodes: dict[int, tuple[float, float, float]]
    tetrahedra: tuple[tuple[int, ...], ...]
    faces: dict[str, tuple[tuple[int, ...], ...]]  # triangles of the named surfaces

    def on(self, name: str) -> set[int]:
        return {node for triangle in self.faces.get(name, ()) for node in triangle}

    def shares(self, name: str) -> dict[int, float]:
        """How much of an even load each node takes. In a triangle of this kind only the middle
        nodes take any, a third each."""
        areas = [self._area(t) for t in self.faces[name]]
        found: dict[int, float] = {}
        for triangle, area in zip(self.faces[name], areas, strict=True):
            for node in triangle[3:]:
                found[node] = found.get(node, 0.0) + area / 3 / math.fsum(areas)
        return found

    def _area(self, triangle: tuple[int, ...]) -> float:
        a, b, c = (self.nodes[n] for n in triangle[:3])
        u = [q - p for p, q in zip(a, b, strict=True)]
        v = [q - p for p, q in zip(a, c, strict=True)]
        cross = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
        return math.hypot(*cross) / 2


def read_msh(text: str) -> Mesh:
    sections: dict[str, list[str]] = {}
    current: list[str] = []
    for line in text.splitlines():
        if line.startswith("$End"):
            continue
        if line.startswith("$"):
            current = sections.setdefault(line[1:], [])
        else:
            current.append(line)
    if not sections.get("MeshFormat", [""])[0].startswith("2.2 0"):
        raise ValueError("Expected a mesh in Gmsh's text format 2.2")
    names = {}
    for line in sections.get("PhysicalNames", [])[1:]:
        dimension, tag, name = line.split(maxsplit=2)
        names[int(dimension), int(tag)] = name.strip('"')
    nodes = {}
    for line in sections["Nodes"][1:]:
        number, x, y, z = line.split()
        nodes[int(number)] = (float(x), float(y), float(z))
    tetrahedra: list[tuple[int, ...]] = []
    faces: dict[str, list[tuple[int, ...]]] = {}
    for line in sections["Elements"][1:]:
        _, kind, tags, *rest = map(int, line.split())
        corners = tuple(rest[tags:])
        if kind == TETRAHEDRON10:
            tetrahedra.append(corners)
        elif kind == TRIANGLE6:
            faces.setdefault(names[2, rest[0]], []).append(corners)
        else:
            raise ValueError(f"Unexpected element of type {kind} in the mesh")
    if not tetrahedra:
        raise ValueError("The mesh has no volume")
    used = {n for t in tetrahedra for n in t}
    return Mesh(
        nodes={n: p for n, p in nodes.items() if n in used}, tetrahedra=tetrahedra, faces=faces
    )
