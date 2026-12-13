#!/usr/bin/python

"""Safe user-supplied python expression evaluation."""

import ast
import dataclasses
import builtins
from typing import Callable
from types import MappingProxyType
from typing import Callable, Optional

__version__ = '2.1.9'


class EvalException(Exception):
    pass


class ValidationException(EvalException):
    pass


class CompilationException(EvalException):
    exc = None
    def __init__(self, exc):
        super().__init__(exc)
        self.exc = exc


class ExecutionException(EvalException):
    exc = None
    def __init__(self, exc):
        super().__init__(exc)
        self.exc = exc


@dataclasses.dataclass
class EvalModel:
    """ eval security model """
    nodes: list = dataclasses.field(default_factory=list)
    allowed_functions: list = dataclasses.field(default_factory=list)
    imported_functions: dict = dataclasses.field(default_factory=dict)
    attributes: list = dataclasses.field(default_factory=list)
    # simple len() limitation for expression. 10k looks to be more than enough.
    max_len: Optional[int] = 10000      # None: no limit

    # maximal depth of the expression AST (in AST nodes, including Expression
    # and Load nodes: depth of 'a' is 3). Does not depend on sys.getrecursionlimit()
    max_depth: Optional[int] = 500      # None: no limit


    def eval_globals(self, extra=None):
        """
        Fresh globals dict for eval() of code validated with this model:
            g = model.eval_globals()
            eval(expr.code, g, data)

        Only builtins listed in allowed_functions are visible (read-only),
        plus imported_functions and optional extra globals.
        '__builtins__' is set last, so neither imported_functions nor extra
        can override it. Safe to reuse g for many eval() calls.
        """
        allowed_builtins = MappingProxyType({
            name: getattr(builtins, name)
            for name in self.allowed_functions
            if hasattr(builtins, name)
        })
        return {
            **self.imported_functions,
            **(extra or {}),
            '__builtins__': allowed_builtins,
        }


    def clone(self):
        return EvalModel(**dataclasses.asdict(self))

    def test_security(self, attacks=None, verbose=False):
        from .security import test_security
        return test_security(attacks=attacks, model=self, verbose=verbose)

    def expr(self, expr):
        return Expr(expr=expr, model=self)

class SafeAST(ast.NodeVisitor):

    """AST-tree walker class."""

    def __init__(self, model: EvalModel):
        self.model = model

    def visit(self, node):
        """
        Walk the tree iteratively (not recursively), so validation does not
        depend on sys.getrecursionlimit(). Reject trees deeper than
        model.max_depth.
        """
        stack = [(node, 1)]
        while stack:
            node, depth = stack.pop()
            if self.model.max_depth is not None and depth > self.model.max_depth:
                raise ValidationException(
                    "Expression is too deeply nested (max_depth={})".format(
                        self.model.max_depth))
            self.generic_visit(node)
            stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))

    def generic_visit(self, node):
        """Check node, raise exception if node is not in whitelist."""

        if type(node).__name__ in self.model.nodes:

            if isinstance(node, ast.Name):
                name = node.id
                if name.startswith('__') and name.endswith('__'):
                    raise ValidationException(f"Access to dunder name {name!r} is not allowed")
                if (hasattr(builtins, name)
                        and name not in ('True', 'False', 'None')
                        and name not in self.model.allowed_functions
                        and name not in self.model.imported_functions):
                    raise ValidationException(f"Builtin name {name!r} is not allowed")


            if isinstance(node, ast.Attribute):
                if node.attr not in self.model.attributes:
                    raise ValidationException(
                        "Attribute {aname} is not allowed".format(
                            aname=node.attr))

            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    if node.func.id not in self.model.allowed_functions and node.func.id not in self.model.imported_functions:
                        raise ValidationException(
                            "Call to function {fname}() is not allowed".format(
                                fname=node.func.id))
                    else:
                        # Call to allowed function. good. No exception
                        pass
                elif isinstance(node.func, ast.Attribute):
                    pass
                    # print("attr:", node.func.attr)
                else:
                    raise ValidationException('Indirect function call')

            # recursion call was here, we do not need it now.
        else:
            raise ValidationException(
                "Node type {optype!r} is not allowed. (whitelist it manually)".format(
                    optype=type(node).__name__))


base_eval_model = EvalModel(
    nodes = [
                # 123, 'asdf'
                'Num', 'Str',
                # any expression or constant
                'Expression', 'Constant',
                # == ...
                'Compare', 'Eq', 'NotEq', 'Gt', 'GtE', 'Lt', 'LtE',
                # variable name
                'Name', 'Load',
                'BinOp',
                'Add', 'Sub', 'USub',
                'Subscript', 'Index',  # person['name']
                'BoolOp', 'And', 'Or', 'UnaryOp', 'Not',  # True and True
                "In", "NotIn",  # "aaa" in i['list']
                "IfExp",  # for if expressions, like: expr1 if expr2 else expr3
                "NameConstant",  # for True and False constants
                "Div", # Mod removed because of "%1000000000d" % 0 attack
                "Is", "IsNot"
            ],
)

mult_eval_model = base_eval_model.clone()

# No RCE, but memory exhaustion attacks: 1e10 ** 1e10, "x" * 1e12, f"{0:1e9}", "%1e9d" % 0
mult_eval_model.nodes.extend(['Mult', 'Mod'])

class Expr():
    def __init__(self, expr, model=None, filename=None):

        self.expr = expr
        self.model = model or base_eval_model
        if self.model.max_len is not None and len(expr) > self.model.max_len:
            raise ValidationException(
                "Expression is too long (max_len={})".format(self.model.max_len))

        try:
            self.node = ast.parse(self.expr, '<usercode>', 'eval')
        except (SyntaxError, ValueError, MemoryError, RecursionError) as e:
            raise CompilationException(e)

        v = SafeAST(model = self.model)
        try:
            v.visit(self.node)
        except RecursionError as e:
            raise CompilationException(e)

        try:
            self.code = compile(self.node, filename or '<usercode>', 'eval')
        except (SyntaxError, ValueError, MemoryError, RecursionError) as e:
            raise CompilationException(e)

    def eval(self, ctx_globals=None, ctx_locals=None):
        ctx_locals = dict() if ctx_locals is None else ctx_locals
        ctx_globals = self.model.eval_globals(ctx_globals)
        try:
            result = eval(self.code, ctx_globals, ctx_locals)
        except Exception as e:
            raise ExecutionException(e)
        return result

    def __str__(self):
        return("Expr(expr={expr!r})".format(expr=self.expr))
