"""Evaluate arithmetic with bounded intermediates before expensive powers run."""
from __future__ import annotations

import ast
import math
import operator


DEFAULT_INTERMEDIATE_FACTOR = 16
_BINARY = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos}


class CalculatorError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind, self.message = kind, message


def _check(value, limit_bits):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalculatorError('not_numeric', 'Expression result is not numeric')
    if (isinstance(value, int) and value.bit_length() > limit_bits
            or isinstance(value, float) and not math.isfinite(value)):
        raise CalculatorError('too_large', 'Expression exceeds resource limits')
    return value


def _power(base, exponent, limit_bits):
    if isinstance(base, int) and isinstance(exponent, int) and exponent > 1:
        magnitude = abs(base)
        # The result has at least (bits - 1) * exponent + 1 bits. The
        # remaining borderline cases compute at most twice the allowed bits.
        # Special bases 0, 1 and -1 do not allocate an enormous integer.
        if magnitude > 1 and (magnitude.bit_length() - 1) * exponent >= limit_bits:
            raise CalculatorError('too_large', 'Expression exceeds resource limits')
    return operator.pow(base, exponent)


def evaluate(tree: ast.AST, *, max_integer_bits: int,
             intermediate_factor: int = DEFAULT_INTERMEDIATE_FACTOR):
    """Walk the caller's validated AST; retain exact Python numeric operators.

    A larger intermediate bound preserves calculations such as
    ``2**5000 // 2**4000``. The dispatcher still enforces the final 4096-bit
    bound, expression length, AST depth, operations and constant types.
    """
    limit = max_integer_bits * max(1, int(intermediate_factor))

    def visit(node):
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise CalculatorError('denied', 'Expression contains a non-numeric constant')
            return _check(node.value, limit)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
            return _check(_UNARY[type(node.op)](visit(node.operand)), limit)
        if isinstance(node, ast.BinOp):
            left, right = visit(node.left), visit(node.right)
            try:
                if isinstance(node.op, ast.Pow):
                    result = _power(left, right, limit)
                elif type(node.op) in _BINARY:
                    result = _BINARY[type(node.op)](left, right)
                else:
                    raise CalculatorError('denied', 'Expression contains a denied operation')
            except ZeroDivisionError:
                raise CalculatorError('undefined', 'Expression is mathematically undefined (division by zero)') from None
            except (OverflowError, MemoryError):
                raise CalculatorError('too_large', 'Expression exceeds resource limits') from None
            return _check(result, limit)
        raise CalculatorError('denied', 'Expression contains a denied operation')

    return visit(tree)
