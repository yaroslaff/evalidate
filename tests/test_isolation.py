"""
Isolation of evaluated expressions from Python builtins and from the model.

Covers the attacks from the security report:
  - access to __builtins__ and dunder names
  - builtins passed as callbacks to allowed functions (map/sorted/max/list.sort)
  - in-place mutation of EvalModel.imported_functions
  - deeply nested expressions raising non-EvalException errors
"""
import builtins
import ast
import sys
import pytest

from evalidate import (Expr, EvalModel, base_eval_model, EvalException,
                       ValidationException, CompilationException, ExecutionException)


def hof_model():
    """Model with calls and callback-accepting builtins allowed."""
    m = base_eval_model.clone()
    m.nodes.extend(['Call', 'List', 'keyword', 'Attribute'])
    m.allowed_functions.extend(['int', 'map', 'max', 'sorted', 'list'])
    m.attributes.extend(['sort'])
    return m


class TestNoModelMutation:

    def test_clone_not_mutated(self):
        m = base_eval_model.clone()
        Expr('1 + 1', model=m).eval()
        Expr('a + 1', model=m).eval(ctx_locals={'a': 1})
        Expr('a + 1', model=m).eval(ctx_globals={'a': 1})
        assert '__builtins__' not in m.imported_functions
        assert m.imported_functions == {}

    def test_base_model_singleton_not_mutated(self):
        Expr('2 + 2').eval()
        assert '__builtins__' not in base_eval_model.imported_functions

    def test_ctx_globals_not_mutated(self):
        g = {'a': 1}
        Expr('a + 1').eval(ctx_globals=g)
        assert g == {'a': 1}


class TestEvalGlobals:

    def test_only_allowed_builtins(self):
        m = base_eval_model.clone()
        m.allowed_functions.extend(['int', 'max'])
        b = m.eval_globals()['__builtins__']
        assert set(b) == {'int', 'max'}
        assert b['int'] is builtins.int

    def test_builtins_read_only(self):
        b = base_eval_model.clone().eval_globals()['__builtins__']
        with pytest.raises(TypeError):
            b['eval'] = eval

    def test_imported_functions_included(self):
        m = base_eval_model.clone()
        m.nodes.append('Call')
        m.imported_functions['one'] = lambda: 1
        e = m.expr('one() + a')
        assert eval(e.code, m.eval_globals(), {'a': 1}) == 2

    def test_extra_cannot_override_builtins(self):
        g = base_eval_model.clone().eval_globals({'__builtins__': builtins.__dict__, 'x': 1})
        assert g['x'] == 1
        assert 'eval' not in g['__builtins__']

    def test_fresh_dict_each_call(self):
        m = base_eval_model.clone()
        assert m.eval_globals() is not m.eval_globals()

    def test_reused_globals_not_changed_by_eval(self):
        m = base_eval_model.clone()
        g = m.eval_globals()
        before = dict(g)
        code = m.expr('price < 100').code
        for price in (1, 200, 50):
            eval(code, g, {'price': price})
        assert g == before


class TestRuntimeIsolation:
    """
    Second layer: even code that never passed SafeAST cannot reach
    builtins outside allowed_functions when run with eval_globals().
    """

    @pytest.mark.parametrize('src', [
        "max(map(exec, ['1']))",
        "sorted(['1'], key=eval)",
        "__import__('os')",
        "open",
    ])
    def test_unvalidated_code_has_no_builtins(self, src):
        code = compile(src, '<raw>', 'eval')
        with pytest.raises(NameError):
            eval(code, hof_model().eval_globals(), {})

    def test_unvalidated_code_cannot_clear_builtins(self):
        code = compile('__builtins__.clear()', '<raw>', 'eval')
        with pytest.raises(AttributeError):
            eval(code, hof_model().eval_globals(), {})
        assert hasattr(builtins, 'len')   # process builtins intact

    def test_expr_eval_hides_unallowed_builtins(self):
        # 'map' is allowed, 'len' is not: must not be reachable at runtime
        m = hof_model()
        code = compile('len', '<raw>', 'eval')
        with pytest.raises(NameError):
            eval(code, m.eval_globals(), {})


class TestNameValidation:

    @pytest.mark.parametrize('src', [
        '__builtins__',
        "__builtins__['open']",
        '__import__',
        '__name__',
        'open',
        'exec',
    ])
    def test_rejected_names(self, src):
        with pytest.raises(ValidationException):
            Expr(src)

    @pytest.mark.parametrize('src', [
        "max(map(exec, ['1']))",
        "list(map(eval, ['1']))",
        "sorted(['1'], key=exec)",
        "max(['1'], key=eval)",
        "['1'].sort(key=exec)",
    ])
    def test_builtins_as_callbacks_rejected(self, src):
        with pytest.raises(ValidationException):
            Expr(src, model=hof_model())

    def test_allowed_callbacks_work(self):
        m = hof_model()
        assert Expr("max(map(int, ['1', '5', '3']))", model=m).eval() == 5
        assert Expr("sorted(['10', '9'], key=int)", model=m).eval() == ['9', '10']

    def test_single_underscore_names_allowed(self):
        # jg -F renames reserved keys to _from, _id, ...
        assert Expr('_from + 1').eval(ctx_locals={'_from': 41}) == 42

    def test_builtin_named_data_field_rejected(self):
        # documented backward-incompatible change
        with pytest.raises(ValidationException):
            Expr('id == 1')

    def test_builtin_named_data_field_allowed_explicitly(self):
        m = base_eval_model.clone()
        m.allowed_functions.append('id')
        assert Expr('id == 1', model=m).eval(ctx_locals={'id': 1}) is True


class TestDeepNesting:

    @pytest.mark.parametrize('src', [
        '1+' * 1000 + '1',
        'not ' * 1000 + '1',
        '-' * 1000 + '1',
        '(' * 1000 + '1' + ')' * 1000,
    ])
    def test_raises_eval_exception(self, src):
        with pytest.raises(EvalException):
            Expr(src)

    def test_reasonable_depth_ok(self):
        assert Expr('1+' * 300 + '1').eval() == 301

    @pytest.mark.parametrize('src', [
        '1+' * 10000 + '1',
        'not ' * 10000 + '1',
    ])
    def test_parser_errors_wrapped(self, src):
        # raise max_len so the input reaches ast.parse(). If that fails with
        # RecursionError / MemoryError, it must become CompilationException.
        # Some Python versions can parse the '1+' chain (3.10, and 3.14
        # depending on the C stack size); max_depth must then reject it.
        m = base_eval_model.clone()
        m.max_len = 10**6
        try:
            ast.parse(src, '<usercode>', 'eval')
        except (MemoryError, RecursionError):
            expected = CompilationException
        else:
            expected = ValidationException
        with pytest.raises(expected):
            Expr(src, model=m)


class TestMalformedInput:

    @pytest.mark.parametrize('src', [
        'a == "\ud800"',    # lone surrogate, e.g. from JSON "\ud800"
        '\udcff',
        'a\x00',            # null byte
    ])
    def test_raises_eval_exception(self, src):
        with pytest.raises(EvalException):
            Expr(src)

    def test_unicode_ok(self):
        assert Expr('x == "\U0001F600"').eval(ctx_locals={'x': '\U0001F600'}) is True


class TestSecurityModels:

    def test_base_model_secure(self):
        assert base_eval_model.test_security()

    def test_hof_model_secure(self):
        assert hof_model().test_security()

    @pytest.mark.parametrize('func', ['eval', 'exec', 'getattr', 'type', 'compile', 'globals', 'vars'])
    def test_dangerous_allowed_function_detected(self, func):
        m = base_eval_model.clone()
        m.nodes.append('Call')
        m.allowed_functions.append(func)
        assert m.test_security() is False

class TestMaxDepth:

    def test_independent_of_recursion_limit(self):
        old = sys.getrecursionlimit()
        try:
            for limit in (1000, 20000):
                sys.setrecursionlimit(limit)
                assert base_eval_model.test_security()
                with pytest.raises(ValidationException):
                    Expr('1+' * 600 + '1')
                assert Expr('1+' * 400 + '1').eval() == 401
        finally:
            sys.setrecursionlimit(old)

    def test_boundary(self):
        m = base_eval_model.clone()
        m.max_depth = 10
        assert Expr('1+' * 8 + '1', model=m).eval() == 9     # depth 10
        with pytest.raises(ValidationException):
            Expr('1+' * 9 + '1', model=m)                     # depth 11

    def test_name_depth(self):
        # Expression -> Name -> Load
        m = base_eval_model.clone()
        m.max_depth = 3
        assert Expr('a', model=m).eval(ctx_locals={'a': 1}) == 1
        m.max_depth = 2
        with pytest.raises(ValidationException):
            Expr('a', model=m)

    def test_clone_keeps_max_depth(self):
        m = base_eval_model.clone()
        m.max_depth = 42
        assert m.clone().max_depth == 42

    def test_none_disables_limit(self):
        m = base_eval_model.clone()
        m.max_depth = None
        assert m.clone().max_depth is None
        assert Expr('1+' * 600 + '1', model=m).eval() == 601    # deeper than default 500

    @pytest.mark.parametrize('src', [
        'a + 1', 'a[b][c]', 'x and (y or (z and w))', 'a if b else c', '1+' * 50 + '1',
    ])
    def test_walk_visits_all_nodes(self, src):
        from evalidate import SafeAST
        visited = []

        class Counting(SafeAST):
            def generic_visit(self, node):
                visited.append(node)
                return super().generic_visit(node)

        tree = ast.parse(src, mode='eval')
        Counting(base_eval_model).visit(tree)
        assert len(visited) == len(list(ast.walk(tree)))


class TestMaxLen:

    def test_boundary(self):
        m = base_eval_model.clone()
        m.max_len = 9
        assert Expr('1+1+1+1+1', model=m).eval() == 5      # len 9
        with pytest.raises(ValidationException):
            Expr('1+1+1+1+11', model=m)                     # len 10

    def test_huge_input_rejected_fast(self):
        with pytest.raises(ValidationException):
            Expr(' and '.join(['a'] * 1000000))             # 6 MB

    def test_clone_keeps_max_len(self):
        m = base_eval_model.clone()
        m.max_len = 42
        assert m.clone().max_len == 42

    def test_none_disables_limit(self):
        m = base_eval_model.clone()
        m.max_len = None
        assert Expr(' and '.join(['a'] * 3000), model=m).eval(ctx_locals={'a': 1}) == 1   # ~18 KB