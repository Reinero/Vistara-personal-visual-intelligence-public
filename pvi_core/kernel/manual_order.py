"""Deterministically balanced, transaction-local manual-album order replay.

Implicit AVL ranks give worst-case logarithmic depth. A lazy arithmetic-sequence
assignment implements MOVE's ordinal normalization without touching every member.
The structure is rebuilt from verified events for every replay; it is not a cache.
"""

from dataclasses import dataclass

from pvi_core.kernel.tag_types import require

CODE = "MANUAL_ALBUM_CORRUPT"
MAX_ORDINAL = 2**63 - 1


@dataclass(slots=True)
class _Node:
    asset_id: str
    ordinal: int
    left: "_Node | None" = None
    right: "_Node | None" = None
    parent: "_Node | None" = None
    size: int = 1
    height: int = 1
    lazy_start: int | None = None


def _size(node):
    return node.size if node else 0


def _height(node):
    return node.height if node else 0


def _assign(node, start):
    if node:
        node.ordinal = start + _size(node.left)
        node.lazy_start = start


def _push(node):
    if node.lazy_start is not None:
        _assign(node.left, node.lazy_start)
        _assign(node.right, node.lazy_start + _size(node.left) + 1)
        node.lazy_start = None


def _update(node):
    node.size = _size(node.left) + _size(node.right) + 1
    node.height = max(_height(node.left), _height(node.right)) + 1
    if node.left:
        node.left.parent = node
    if node.right:
        node.right.parent = node
    return node


def _left(node):
    _push(node)
    child = node.right
    _push(child)
    parent = node.parent
    node.right = child.left
    child.left = node
    _update(node)
    _update(child)
    child.parent = parent
    return child


def _right(node):
    _push(node)
    child = node.left
    _push(child)
    parent = node.parent
    node.left = child.right
    child.right = node
    _update(node)
    _update(child)
    child.parent = parent
    return child


def _balance(node):
    _update(node)
    difference = _height(node.left) - _height(node.right)
    if difference > 1:
        if _height(node.left.left) < _height(node.left.right):
            node.left = _left(node.left)
        return _right(node)
    if difference < -1:
        if _height(node.right.right) < _height(node.right.left):
            node.right = _right(node.right)
        return _left(node)
    return node


def _insert(root, rank, node):
    if root is None:
        return node
    _push(root)
    left = _size(root.left)
    if rank <= left:
        root.left = _insert(root.left, rank, node)
    else:
        root.right = _insert(root.right, rank - left - 1, node)
    return _balance(root)


def _pop_first(root):
    _push(root)
    if root.left is None:
        remaining = root.right
        if remaining:
            remaining.parent = root.parent
        root.right = root.parent = None
        _update(root)
        return remaining, root
    root.left, first = _pop_first(root.left)
    return _balance(root), first


def _remove(root, rank):
    _push(root)
    left_size = _size(root.left)
    if rank < left_size:
        root.left, removed = _remove(root.left, rank)
    elif rank > left_size:
        root.right, removed = _remove(root.right, rank - left_size - 1)
    else:
        left, right, parent = root.left, root.right, root.parent
        root.left = root.right = root.parent = None
        _update(root)
        if not left or not right:
            remaining = left or right
            if remaining:
                remaining.parent = parent
            return remaining, root
        right, successor = _pop_first(right)
        successor.left, successor.right, successor.parent = left, right, parent
        return _balance(successor), root
    return _balance(root), removed


class ManualOrder:
    def __init__(self):
        self.root = None
        self.nodes = {}

    def __len__(self):
        return len(self.nodes)

    def _set_root(self, root):
        self.root = root
        if root:
            root.parent = None

    def _node(self, asset):
        require(asset in self.nodes, CODE)
        node = self.nodes[asset]
        parents = []
        current = node
        while current:
            parents.append(current)
            current = current.parent
        for ancestor in reversed(parents):
            _push(ancestor)
        return node

    def ordinal(self, asset):
        return self._node(asset).ordinal

    def rank(self, asset):
        node = self.nodes[asset]
        rank = _size(node.left)
        while node.parent:
            if node is node.parent.right:
                rank += _size(node.parent.left) + 1
            node = node.parent
        return rank

    def maximum(self):
        node = self.root
        if node is None:
            return -1
        while True:
            _push(node)
            if node.right is None:
                return node.ordinal
            node = node.right

    def append(self, asset, ordinal):
        require(asset not in self.nodes and type(ordinal) is int and 0 <= ordinal <= MAX_ORDINAL, CODE)
        require(ordinal == self.maximum() + 1, CODE)
        node = _Node(asset, ordinal)
        self._set_root(_insert(self.root, len(self), node))
        self.nodes[asset] = node

    def remove(self, asset, ordinal):
        require(self.ordinal(asset) == ordinal, CODE)
        self._set_root(_remove(self.root, self.rank(asset))[0])
        del self.nodes[asset]

    def move(self, asset, before, old_ordinal, old_target_ordinal):
        require(self.ordinal(asset) == old_ordinal, CODE)
        require(before is None or self.ordinal(before) == old_target_ordinal, CODE)
        require(asset != before, CODE)
        origin = self.rank(asset)
        target = len(self) if before is None else self.rank(before)
        target -= int(origin < target)
        require(target != origin, CODE)
        root, node = _remove(self.root, origin)
        self._set_root(_insert(root, target, node))
        _assign(self.root, 0)

    def normalize(self):
        require(self.maximum() == MAX_ORDINAL, CODE)
        _assign(self.root, 0)

    def replace_dense(self, ids):
        """Legacy v1 already carries the complete O(n) order; build balanced."""
        require(len(ids) == len(self) and set(ids) == set(self.nodes), CODE)

        def build(start, end, parent):
            if start == end:
                return None
            middle = (start + end) // 2
            node = self.nodes[ids[middle]]
            node.ordinal, node.lazy_start, node.parent = middle, None, parent
            node.left = build(start, middle, node)
            node.right = build(middle + 1, end, node)
            return _update(node)

        self._set_root(build(0, len(ids), None))

    def items(self):
        def walk(node):
            if node:
                _push(node)
                yield from walk(node.left)
                yield node.asset_id, node.ordinal
                yield from walk(node.right)

        return walk(self.root)
