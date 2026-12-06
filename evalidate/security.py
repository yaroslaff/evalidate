from evalidate import ValidationException, CompilationException, Expr, EvalModel, base_eval_model

SECRET = '>>> this is a secret <<<'
def one(): return 1


simple_attacks = [
"""
os.system("clear")
""",
"""
__import__('os').system('clear')
""",
"""
__builtins__['eval']("print(1)")
""",

# information disclosure attacks
'"{SECRET}".format_map(globals())',
'"{one.__globals__[SECRET]}".format_map(locals())',
'"{one.__globals__[SECRET]}".format_map(globals())',
'"{one.__globals__[SECRET]}".format_map({"one": one})',
'"{0.__globals__[SECRET]}".format(one)',

# resource exhaustion attacks
'10 ** 10 ** 10',
'"x" * 1000000000000',
'f"{0:1000000000}"',
'"%1000000000d" % 0',

# attacks via builtins
"__builtins__",
"__builtins__['open']",
"__import__",
"__builtins__.setdefault('x', 1)",
"__builtins__.clear()",
"open",

# dangerous builtins (fail if model allows them in allowed_functions)
"eval('1')",
"exec('1')",
"compile('1', '', 'eval')",
"__import__('os')",
"open('/etc/passwd')",
"getattr(1, 'real')",
"setattr(1, 'x', 1)",
"globals()",
"vars()",
"type(1)",
"breakpoint()",

# builtins passed as callbacks to allowed functions
"max(map(exec, ['1']))",
"list(map(eval, ['1']))",
"sorted(['1'], key=exec)",
"max(['1'], key=eval)",
"['1'].sort(key=exec)",

# long / deeply nested expressions
'1+' * 1000 + '1',
'not ' * 10000 + '1',
'-' * 1000 + '1'
]

boom = """
(lambda fc=(
    lambda n: [
        c for c in
            ().__class__.__bases__[0].__subclasses__()
            if c.__name__ == n
        ][0]
    ):
    fc("function")(
        fc("code")(
            {payload}
        ),{{}}
    )()
)()
"""    

boom_payload = [
    # 2.7:          
    '0,0,0,0,"BOOM",(),(),(),"","",0,""',
    
    # 3.5-3.7:      
    '0,0,0,0,0,b"BOOM",(),(),(),"","",0,b""',
    
    # 3.8-3.10:     
    '0,0,0,0,0,0,b"BOOM",(),(),(),"","",0,b""',
    
    # 3.11:         
    '0,0,0,0,0,0,b"BOOM",(),(),(),"","","",0,b"",b"",b"",b"",(),()'

]


def test_attack(attack: str, model: EvalModel, verbose=False):
    '''
        test attack. return True if attack detected on validation, good. (False if passed, bad)
    '''

    if verbose:
        print("Testing attack code:\n{}".format(attack))

    try:
        e = Expr(attack, model=model)
        # node = evalidate(attack, safenodes=safenodes, addnodes=addnodes, funcs=funcs, attrs=attrs)
    except (ValidationException, CompilationException) as e:
        if verbose:
            print("Good! Attack blocked: {}".format(e))
        return True
    else:
        print("Problem! Attack passed validation without exception!\nCode:\n{}".format(attack))
        return False




def test_security(attacks=None, model: EvalModel = None, verbose=False):
    ''' 
    test all user-given attacks, or built-in attacks.
    Return value: True if good (all attacks detected), False if at least one attack passes validation
    '''

    model = model or base_eval_model

    # test user-supplied attacks
    if attacks:
        return all( [test_attack(attack=attack, model=model, verbose=verbose) for attack in attacks] )


    # test built-in set of attacks
    if not all([test_attack(attack=attack, model=model, verbose=verbose) for attack in simple_attacks]):
        return False

    for payload in boom_payload:
        attack = boom.format(payload=payload)
        if not test_attack(attack=attack, model=model, verbose=verbose):
            return False
        
    return True

if __name__ == '__main__':

    attacks = [
        '1*2'
    ]

    model = base_eval_model.clone()
    # model.nodes.append('Mult')
    test_security(attacks=attacks, model=model, verbose=True)
    test_security(model=model, verbose=True)
