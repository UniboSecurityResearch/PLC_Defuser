"""The guided verification checks a POU on its own, with what it needs from
the rest of the program: it must find the bombs that the model of the whole
program finds, and the Trigger Detector must send it there."""

import time

import pytest

from plc_defuser.cfg import build_cfg
from plc_defuser.formal import build_transition_system, simulate, verify
from plc_defuser.formal.terms import evaluate
from plc_defuser.locations import (AddressMap, Locations, _place, _same_place, given_twice, instance_counts,
                                   reached)
from plc_defuser.st import parse_program
from plc_defuser.stdlib import std_inputs
from plc_defuser.st import ast as A
from plc_defuser.triggers import detect, ld_definitions, with_earlier_values

from test_memory import LOOP, verdicts

FB = 'FUNCTION_BLOCK %s\n%s\nEND_FUNCTION_BLOCK\n'
MAIN = 'PROGRAM main\nVAR_INPUT v : INT; go : BOOL; END_VAR\nVAR i : INT; END_VAR\n%s\nEND_PROGRAM\n'
EXT = 'VAR_EXTERNAL g : INT; END_VAR\n'
READER = FB % ('A', EXT + 'VAR i : INT; END_VAR\nIF g = 77 THEN LOOP END_IF;')
INNER = FB % ('B', 'VAR_INPUT v : INT; END_VAR\nVAR_OUTPUT x, y : INT; END_VAR\nVAR i : INT; END_VAR\n'
              'IF v = 1 AND x = 5 AND y = 7 THEN LOOP END_IF;')
HOLD = FB % ('Hold', 'VAR_INPUT x : INT; END_VAR\n;')
COPY = FB % ('Copy', 'VAR_INPUT x : INT; END_VAR\nVAR_OUTPUT y : INT; END_VAR\ny := x;')
CONFIG = ('CONFIGURATION c\n%s\nRESOURCE r ON PLC\nTASK t(INTERVAL := T#20ms, PRIORITY := 0);\n'
          'PROGRAM one WITH t : main;\nEND_RESOURCE\nEND_CONFIGURATION\n')

BOMBS = {
    # what other code writes
    'the program writes its own VAR_GLOBAL': READER + MAIN % (
        'VAR_GLOBAL g : INT; END_VAR VAR a1 : A; END_VAR\ng := v; a1();'),
    'a global timer called by the program': FB % ('A', 'VAR_EXTERNAL t : TON; END_VAR\nVAR i : INT; '
        'END_VAR\nIF t.Q THEN LOOP END_IF;') + MAIN % ('VAR_EXTERNAL t : TON; END_VAR VAR a1 : A; '
        'END_VAR\nt(IN := TRUE, PT := T#1s); a1();') + 'VAR_GLOBAL t : TON; END_VAR',
    'a global block called by the program': FB % ('Count', 'VAR_OUTPUT n : INT; END_VAR\nn := n + 1;')
        + FB % ('A', 'VAR_EXTERNAL c : Count; END_VAR\nVAR i : INT; END_VAR\nIF c.n = 5 THEN LOOP '
        'END_IF;') + MAIN % ('VAR_EXTERNAL c : Count; END_VAR VAR a1 : A; END_VAR\nc(); a1();')
        + 'VAR_GLOBAL c : Count; END_VAR',
    'the parameter of a global block set by the program': FB % ('Hold', 'VAR_INPUT x : INT; END_VAR\n;')
        + FB % ('A', 'VAR_EXTERNAL c : Hold; END_VAR\nVAR i : INT; END_VAR\nIF c.x = 77 THEN LOOP END_IF;')
        + MAIN % ('VAR_EXTERNAL c : Hold; END_VAR VAR a1 : A; END_VAR\nc(x := v); a1();')
        + 'VAR_GLOBAL c : Hold; END_VAR',
    'a VAR_IN_OUT that a function writes': 'FUNCTION f : INT\nVAR_IN_OUT p : INT; END_VAR\n' + EXT
        + 'p := g;\nf := 0;\nEND_FUNCTION\nVAR_GLOBAL g AT %IW0 : INT; END_VAR\n' + MAIN % (
        'VAR k : INT; END_VAR\nk := 1;\ni := f(p := k);\nIF k = 77 THEN LOOP END_IF;'),
    'a member of a block written by another block': FB % ('Hold', 'VAR_INPUT x : INT; END_VAR\n;')
        + FB % ('Set', 'VAR_IN_OUT h : Hold; END_VAR\nVAR_INPUT v : INT; END_VAR\nh.x := v;') + MAIN % (
        'VAR h1 : Hold; s : Set; END_VAR\nh1.x := 0;\ns(h := h1, v := v);\nIF h1.x = 77 THEN LOOP END_IF;'),
    'the second argument without a name': FB % ('Hold', 'VAR_INPUT x, y : INT; END_VAR\n;') + MAIN % (
        'VAR h : Hold; END_VAR\nh(3, v);\nIF h.y = 77 THEN LOOP END_IF;'),
    'a condition that a called block changes': FB % ('A', 'VAR_IN_OUT p : BOOL; END_VAR\nVAR t : TON; '
        'END_VAR\nt(IN := TRUE, PT := T#1s);\np := t.Q;') + MAIN % (
        'VAR a1 : A; b : BOOL; END_VAR\nb := v > 5;\na1(p := b);\nIF b THEN LOOP END_IF;'),
    'a timer passed as VAR_IN_OUT': FB % ('A', 'VAR_IN_OUT t : TON; END_VAR\nVAR i : INT; END_VAR\n'
        'IF t.Q THEN LOOP END_IF;') + MAIN % ('VAR a1 : A; t : TON; END_VAR\n'
        't(IN := TRUE, PT := T#1s); a1(t := t);'),
    'a function writes an output': 'FUNCTION setq : INT\nVAR_INPUT v : INT; END_VAR\n%QW0 := v;\n'
        'setq := 0;\nEND_FUNCTION\n' + FB % ('A', 'VAR x AT %QW0 : INT; i : INT; END_VAR\nIF x = 77 '
        'THEN LOOP END_IF;\nx := 3;') + MAIN % 'VAR a1 : A; END_VAR\ni := setq(v); a1();',
    'two instances in a library': FB % ('A', EXT + 'VAR_INPUT v : INT; END_VAR\nVAR i, n : INT; '
        'END_VAR\nIF n = 0 AND g = 77 THEN LOOP END_IF;\nn := 1;\ng := v;')
        + 'VAR_GLOBAL g : INT; END_VAR',
    'a global with an address, read under another name': FB % ('A', 'VAR x AT %QW0 : INT; i : INT; '
        'END_VAR\nIF x = 77 THEN LOOP END_IF;') + MAIN % (EXT + 'VAR a1 : A; END_VAR\na1();\ng := v;')
        + 'VAR_GLOBAL g AT %QW0 : INT; END_VAR',
    'an address written as a word and read as a REAL': MAIN % ('VAR x AT %QD0 : REAL; END_VAR\nx := 0.0;\n'
        '%QD0 := v;\nIF x = 75.0 THEN LOOP END_IF;'),
    'two blocks of a library': READER + FB % ('W', EXT + 'VAR_INPUT v : INT; END_VAR\ng := v;')
        + 'VAR_GLOBAL g : INT; END_VAR',
    'a timer that writes an address': MAIN % ('VAR t : TON; END_VAR\nt(IN := TRUE, PT := T#1s);\n'
        '%QX0.0 := t.Q;\nIF %QX0.0 THEN LOOP END_IF;'),
    'an output written by a block that nobody calls': FB % ('w', 'VAR o AT %QW0 : INT; END_VAR\no := 1;')
        + MAIN % 'VAR w1 : w; cmd AT %QW0 : INT; END_VAR\nIF cmd = 77 THEN LOOP END_IF;',
    'what a function of a library writes': 'FUNCTION setg : INT\nVAR_INPUT v : INT; END_VAR\n' + EXT
        + 'g := v;\nsetg := 0;\nEND_FUNCTION\n' + READER + 'VAR_GLOBAL g : INT; END_VAR',
    'an instance with the name of another program': FB % ('Set', 'VAR_INPUT v : INT; END_VAR\n' + EXT
        + 'g := v;') + READER + 'PROGRAM Pump\nVAR k : INT; END_VAR\nk := 1;\nEND_PROGRAM\n' + MAIN % (
        'VAR pump : Set; a1 : A; END_VAR\npump(v := v); a1();') + 'VAR_GLOBAL g : INT; END_VAR',
    'a block called by its name and through a parameter': FB % ('T', 'VAR_INPUT n : INT; END_VAR\n'
        'VAR_OUTPUT q : INT; END_VAR\n__TRY q := n; __CATCH q := 10 * n; __ENDTRY;') + FB % (
        'run', 'VAR_IN_OUT b : T; END_VAR\nb(n := 7);') + MAIN % (
        'VAR_EXTERNAL w : T; END_VAR VAR r : run; END_VAR\nIF v = 1 THEN w(n := 1); END_IF;\nr(b := w);\n'
        'IF v = 2 AND w.q = 70 THEN LOOP END_IF;') + 'VAR_GLOBAL w : T; END_VAR',
    'a parameter that the block also reaches by its address': FB % ('B', 'VAR_IN_OUT p : INT; END_VAR\n'
        'VAR_INPUT v : INT; END_VAR\n%QW0 := v;') + MAIN % (
        'VAR x AT %QW0 : INT; b1 : B; END_VAR\nb1(p := x, v := v);\nIF x = 77 THEN LOOP END_IF;\nx := 0;'),
    'a parameter that the block also reaches in another block': HOLD + FB % (
        'B', 'VAR_IN_OUT p : INT; h : Hold; END_VAR\nVAR_INPUT v : INT; END_VAR\nVAR_OUTPUT y : INT; END_VAR\n'
        'p := 0;\nh.x := v;\ny := p;') + MAIN % (
        'VAR b1 : B; h1 : Hold; END_VAR\nb1(p := h1.x, h := h1, v := v);\n'
        'IF b1.y = 75 AND v = 75 THEN LOOP END_IF;'),
    'a parameter that is a variable of the block': FB % (
        'B', 'VAR_IN_OUT p : INT; END_VAR\nVAR_INPUT v : INT; END_VAR\nVAR_OUTPUT y : INT; END_VAR\n'
        'y := v;\np := p + 1;') + MAIN % (
        'VAR b1 : B; END_VAR\nb1(p := b1.y, v := v);\nIF b1.y = 76 THEN LOOP END_IF;'),
    'a block copied to another one': HOLD + MAIN % (
        'VAR a, b : Hold; END_VAR\na(x := v);\nb := a;\nIF b.x = 77 THEN LOOP END_IF;'),
    # what the Trigger Detector follows
    'a call of a block inside another one': FB % ('W', 'VAR i : INT; END_VAR\nLOOP') + FB % (
        'M', 'VAR_OUTPUT w1 : W; END_VAR\n;') + MAIN % 'VAR m1 : M; END_VAR\nIF v = 75 THEN m1.w1(); END_IF;',
    'an output of a block inside another one': COPY + FB % (
        'Has', 'VAR_INPUT x : INT; END_VAR\nVAR_OUTPUT o : Copy; END_VAR\no(x := x);') + MAIN % (
        'VAR r : Has; END_VAR\nr(x := v);\nIF r.o.y = 77 THEN LOOP END_IF;'),
    'a block inside another one called from outside': COPY + FB % (
        'M', 'VAR_OUTPUT w1 : Copy; END_VAR\n;') + MAIN % (
        'VAR m1 : M; END_VAR\nm1.w1(x := v);\nIF m1.w1.y = 77 THEN LOOP END_IF;'),
    'a local variable of a block': FB % ('B', 'VAR_INPUT x : INT; END_VAR\nVAR loc : INT; END_VAR\nloc := x;')
        + MAIN % 'VAR c : B; END_VAR\nc(x := v);\nIF c.loc = 77 THEN LOOP END_IF;',
    'a member of a block in a parameter': COPY + FB % (
        'Has', 'VAR_OUTPUT o : Copy; END_VAR\n;') + FB % (
        'B', 'VAR_IN_OUT h : Has; END_VAR\nVAR i : INT; END_VAR\nIF h.o.y = 77 THEN LOOP END_IF;') + MAIN % (
        'VAR b1 : B; h1 : Has; END_VAR\nh1.o(x := v);\nb1(h := h1);'),
    'an address that overlaps a variable, given to a block': FB % (
        'B', 'VAR_IN_OUT p : INT; END_VAR\nVAR_INPUT v : INT; END_VAR\np := v;') + MAIN % (
        'VAR x AT %MB3 : INT; b1 : B; END_VAR\nx := 0;\nb1(p := %MW1, v := v);\n'
        'IF v = 1 AND x = 77 THEN LOOP END_IF;'),
    'a counter in a VAR_IN_OUT of a block': FB % ('Inc', 'VAR_IN_OUT p : INT; END_VAR\np := p + 1;')
        + MAIN % 'VAR c : Inc; n : INT; END_VAR\nc(p := n);\nIF n > 5 THEN LOOP END_IF;',
    'a counter in a VAR_IN_OUT of a function': 'FUNCTION inc : INT\nVAR_IN_OUT p : INT; END_VAR\n'
        'p := p + 1;\ninc := 0;\nEND_FUNCTION\n' + MAIN % (
        'VAR n : INT; END_VAR\ni := inc(p := n);\nIF n > 5 THEN LOOP END_IF;'),
    'a counter through the output of a block': FB % ('Next', 'VAR_INPUT x : INT; END_VAR\nVAR_OUTPUT y : INT; '
        'END_VAR\ny := x + 1;') + MAIN % 'VAR c : Next; END_VAR\nc(x := c.y);\nIF c.y > 5 THEN LOOP END_IF;',
    'a counter in the input of a block': HOLD + MAIN % (
        'VAR c : Hold; END_VAR\nc.x := c.x + 1;\nIF c.x > 5 THEN LOOP END_IF;'),
    'a counter with two names': MAIN % ('VAR a AT %QW0 : INT; b AT %QW0 : INT; END_VAR\nb := a + 1;\n'
        'IF a > 5 THEN LOOP END_IF;'),
    'a counter written by its address': MAIN % ('VAR a AT %QW0 : INT; END_VAR\n%QW0 := a + 1;\n'
        'IF a > 5 THEN LOOP END_IF;'),
    'a copy of a variable that changes': MAIN % ('VAR old, x : BOOL; END_VAR\nold := x;\nx := NOT x;\n'
        'IF x AND NOT old AND v = 75 THEN LOOP END_IF;'),
    'the parameter of a block that has an address': FB % (
        'B', 'VAR_INPUT x AT %QW0 : INT; END_VAR\nVAR i : INT; END_VAR\nIF x = 75 THEN LOOP END_IF;\nx := 0;')
        + MAIN % 'VAR b1 : B; END_VAR\nb1(x := v);',
    'a counter in a block given to another one': HOLD + FB % (
        'C', 'VAR_IN_OUT h : Hold; END_VAR\nh.x := h.x + 1;') + MAIN % (
        'VAR c : C; h1 : Hold; END_VAR\nc(h := h1);\nIF h1.x > 5 THEN LOOP END_IF;'),
    'a counter that is a parameter': FB % (
        'C', 'VAR_IN_OUT n : INT; END_VAR\nVAR i : INT; END_VAR\nn := n + 1;\nIF n > 5 THEN LOOP END_IF;')
        + MAIN % 'VAR c : C; k : INT; END_VAR\nc(n := k);',
    'a counter in an input that the call leaves out': HOLD + MAIN % (
        'VAR c : Hold; END_VAR\nc();\nIF c.x > 5 THEN LOOP END_IF;\nc.x := c.x + 1;'),
    'a counter in an input that the block also writes': FB % (
        'C', 'VAR_INPUT x : INT; END_VAR\nx := x + 1;') + MAIN % 'VAR c : C; END_VAR\nc();\nIF c.x > 5 THEN LOOP END_IF;',
    'a counter in an input of a block inside another': HOLD + FB % (
        'C', 'VAR_INPUT h : Hold; END_VAR\n;') + MAIN % (
        'VAR c : C; END_VAR\nc();\nIF c.h.x > 5 THEN LOOP END_IF;\nc.h.x := c.h.x + 1;'),
    'a counter in an input of a standard block': MAIN % (
        'VAR c : CTU; END_VAR\nc(CU := go);\nIF c.PV > 5 THEN LOOP END_IF;\nc.PV := c.PV + 1;'),
    'a counter in the condition of the endless loop': MAIN % (
        'VAR n : INT; END_VAR\nn := n + 1;\nWHILE n > 5 DO n := n * 1; END_WHILE;'),
    'a counter in an input that only the block reads': COPY + MAIN % (
        'VAR c : Copy; END_VAR\nc();\nIF c.y > 5 THEN LOOP END_IF;\nc.x := c.y + 1;'),
    'a global counter in a function': (
        'FUNCTION f : INT\nVAR_EXTERNAL g : INT; END_VAR\ng := g + 1;\nf := 0;\nEND_FUNCTION\n') + MAIN % (
        EXT + 'VAR n : INT; END_VAR\nn := f();\nIF g > 5 THEN LOOP END_IF;') + 'VAR_GLOBAL g : INT; END_VAR',
    'a counter in the condition of its loop': MAIN % (
        'VAR n : INT; f : BOOL; END_VAR\nf := TRUE;\nWHILE f AND n < 7 DO n := n + 1; f := FALSE; END_WHILE;\n'
        'IF n > 5 THEN LOOP END_IF;'),
    'a counter in a loop': MAIN % (
        'VAR n, k : INT; END_VAR\nk := 0;\nWHILE k < 1 DO n := n + 1; k := k + 1; END_WHILE;\n'
        'IF n > 5 THEN LOOP END_IF;'),
    'a chain through a variable that changes': (MAIN % (
        'VAR x : INT; a, b : BOOL; END_VAR\nx := v;\na := low < x;\nb := x < high;\nx := 0;\n'
        'IF a AND b THEN LOOP END_IF;')).replace('v : INT', 'low, v, high : INT'),
    'a Boolean that a loop sets in a branch': MAIN % (
        'VAR k : INT; b : BOOL; END_VAR\nIF go THEN k := 0; WHILE k < 1 DO b := v > 3; k := k + 1; END_WHILE; END_IF;\n'
        'IF b THEN LOOP END_IF;'),
    'a Boolean read before the loop that sets it': MAIN % (
        'VAR k : INT; b : BOOL; END_VAR\nIF b THEN LOOP END_IF;\nFOR k := 1 TO v DO b := v > 90; END_FOR;'),
    'a counter of a loop that another POU reads': FB % (
        'C', 'VAR_OUTPUT n : INT; END_VAR\nVAR f : BOOL; END_VAR\nf := TRUE;\n'
        'WHILE f AND n < 7 DO n := n + 1; f := FALSE; END_WHILE;') + MAIN % (
        'VAR c : C; END_VAR\nc();\nIF c.n > 5 THEN LOOP END_IF;'),
    'a local counter of a loop that another POU reads': FB % (
        'C', 'VAR n : INT; f : BOOL; END_VAR\nf := TRUE;\n'
        'WHILE f AND n < 7 DO n := n + 1; f := FALSE; END_WHILE;') + MAIN % (
        'VAR c : C; END_VAR\nc();\nIF c.n > 5 THEN LOOP END_IF;'),
    'a counter in a block given to another': COPY + FB % (
        'O', 'VAR_INPUT b1 : Copy; END_VAR\nVAR_OUTPUT y : INT; END_VAR\ny := b1.y;') + MAIN % (
        'VAR c : Copy; o1 : O; END_VAR\nc(x := c.y + 1);\no1(b1 := c);\nIF o1.y > 5 THEN LOOP END_IF;'),
    'the member of a block given to another': COPY + FB % (
        'O', 'VAR_INPUT b1 : Copy; END_VAR\nVAR_OUTPUT y : INT; END_VAR\ny := 1;') + MAIN % (
        'VAR c : Copy; o1 : O; END_VAR\nc(x := c.y + 1);\no1(b1 := c);\nIF o1.b1.y > 5 THEN LOOP END_IF;'),
    'a counter in a block given to a function': COPY + (
        'FUNCTION f : INT\nVAR_INPUT b1 : Copy; END_VAR\nf := b1.y;\nEND_FUNCTION\n') + MAIN % (
        'VAR c : Copy; n : INT; END_VAR\nc(x := c.y + 1);\nn := f(c);\nIF n > 5 THEN LOOP END_IF;'),
    'a counter of a loop with an address': MAIN % (
        'VAR f : BOOL; x AT %QW0 : INT; y AT %QW0 : INT; END_VAR\nf := TRUE;\n'
        'WHILE f AND x < 7 DO x := x + 1; f := FALSE; END_WHILE;\nIF y > 5 THEN LOOP END_IF;'),
    'a global counter without VAR_EXTERNAL': (
        'FUNCTION f : INT\ng := g + 1;\nf := 0;\nEND_FUNCTION\n') + MAIN % (
        'VAR n : INT; END_VAR\nn := f();\nIF g > 5 THEN LOOP END_IF;') + 'VAR_GLOBAL g : INT; END_VAR',
    'a counter in a parameter of a function': (
        'FUNCTION f : INT\nVAR_IN_OUT n : INT; END_VAR\nVAR i : INT; END_VAR\nn := n + 1;\n'
        'IF n > 5 THEN LOOP END_IF;\nf := 0;\nEND_FUNCTION\n') + MAIN % 'VAR n : INT; END_VAR\ni := f(n := n);',
    'a counter through an input of an input': COPY + FB % (
        'O', 'VAR_INPUT b1 : Copy; END_VAR\nVAR_OUTPUT y : INT; END_VAR\ny := b1.x;') + MAIN % (
        'VAR o1 : O; END_VAR\no1();\nIF o1.y > 5 THEN LOOP END_IF;\no1.b1.x := o1.y + 1;'),
    'an input and its earlier value': MAIN % (
        'VAR s, was, door : BOOL; END_VAR\ns := go;\nwas := s;\ns := v > 3;\ndoor := v < 90;\n'
        'IF s AND NOT was AND v = 77 THEN LOOP END_IF;'),
    'one definition for two values': MAIN % (
        'VAR x : INT; c, was : BOOL; END_VAR\nx := v;\nc := x > 75;\nwas := c;\nx := i;\nc := x > 75;\n'
        'IF was AND NOT c AND v = 80 THEN LOOP END_IF;'),
    'a condition that looks impossible': MAIN % (
        'VAR b : BOOL; END_VAR\nb := go;\nIF b THEN\nb := FALSE;\nIF NOT b AND v = 75 THEN LOOP END_IF;\nEND_IF;'),
    'the only comparison is on an earlier value': MAIN % (
        'VAR a, t : BOOL; END_VAR\nt := go;\na := t AND v = 75;\nt := NOT t;\nIF a AND NOT t THEN LOOP END_IF;'),
    'an address that changes after a comparison': MAIN % (
        'VAR x AT %QW0 : INT; z AT %QW0 : INT; END_VAR VAR_TEMP old : BOOL; END_VAR\nx := v;\nold := x = 75;\n'
        'z := 0;\nIF old AND x <> 75 THEN LOOP END_IF;'),
    'a value given to a method': FB % (
        'H', 'VAR_OUTPUT y : INT; END_VAR\n;\nMETHOD Set : BOOL\nVAR_INPUT n : INT; END_VAR\ny := n;\nEND_METHOD')
        + MAIN % 'VAR h : H; END_VAR\nh.Set(n := v);\nIF h.y <> 77 THEN LOOP END_IF;',
    'a comparison of a variable that changes': MAIN % (
        'VAR w : INT; old : BOOL; END_VAR\nw := v;\nold := w = 75;\nw := 0;\nIF old THEN LOOP END_IF;'),
    # initial values
    'initial values given in two places': INNER + FB % ('A', 'VAR_INPUT v : INT; END_VAR\nVAR b1 : B '
        ':= (x := 5); END_VAR\nb1(v := v);') + MAIN % ('VAR a1 : A := (b1 := (y := 7)); END_VAR\n'
        'a1(v := v);'),
    'initial values in a library': INNER + FB % ('A', 'VAR_INPUT v : INT; END_VAR\nVAR b1 : B := (x := '
        '5, y := 7); END_VAR\nb1(v := v);'),
    'an initial value that is a constant': INNER + MAIN % (
        'VAR CONSTANT K : INT := 5; END_VAR VAR b1 : B := (x := K, y := 7); END_VAR\nb1(v := v);'),
    'initial values with a constant declared later': INNER + MAIN % (
        'VAR b1 : B := (x := K, y := 7); END_VAR VAR CONSTANT K : INT := 5; END_VAR\nb1(v := v);'),
    'a constant declared later': MAIN % ('VAR_EXTERNAL g : INT; END_VAR\nIF v = 3 AND g = 5 THEN LOOP '
        'END_IF;') + CONFIG % 'VAR_GLOBAL g : INT := K; END_VAR\nVAR_GLOBAL CONSTANT K : INT := 5; END_VAR',
    'a local constant declared later': MAIN % (
        'VAR a : INT := K; END_VAR VAR CONSTANT K : INT := 5; END_VAR\nIF v = 3 AND a = 5 THEN LOOP '
        'END_IF;'),
    'initial values of a global block': INNER + MAIN % (
        'VAR_EXTERNAL b1 : B; END_VAR\nb1(v := v);') + 'VAR_GLOBAL b1 : B := (x := 5, y := 7); END_VAR',
    # names of one variable
    'a VAR_GLOBAL of the program written by a block': FB % ('A', EXT + 'VAR_INPUT w : INT; END_VAR\n'
        'g := w;') + MAIN % ('VAR_GLOBAL g : INT; END_VAR VAR a1 : A; END_VAR\na1(w := v);\n'
        'IF g = 77 THEN LOOP END_IF;'),
    'a global block before the global that it uses': READER.replace('A\n', 'B\n', 1) + MAIN % (
        'VAR_EXTERNAL b1 : B; g : INT; END_VAR\ng := v; b1();') + CONFIG % (
        'VAR_GLOBAL b1 : B; g : INT; END_VAR'),
    'a global block with a global declared nowhere': READER.replace('A\n', 'B\n', 1) + MAIN % (
        'VAR_EXTERNAL b1 : B; END_VAR\nb1();') + CONFIG % 'VAR_GLOBAL b1 : B; END_VAR',
    'an address given as VAR_IN_OUT and written': FB % ('B', 'VAR_IN_OUT p : INT; END_VAR\nVAR_INPUT '
        'v : INT; END_VAR\nVAR o AT %QW0 : INT; END_VAR\no := v;') + MAIN % (
        'VAR x AT %QW0 : INT; b1 : B; END_VAR\nb1(p := x, v := v);\nIF x = 77 THEN LOOP END_IF;\n'
        'x := 0;'),
    'a global given as VAR_IN_OUT and read': FB % ('B', 'VAR_IN_OUT p : INT; END_VAR\nVAR_INPUT v : INT;'
        ' END_VAR\n' + EXT + 'VAR i : INT; END_VAR\np := v;\nIF g = 77 THEN LOOP END_IF;\np := 0;')
        + MAIN % (EXT + 'VAR b1 : B; END_VAR\nb1(p := g, v := v);') + 'VAR_GLOBAL g : INT; END_VAR',
    'one variable for two VAR_IN_OUT': 'FUNCTION f : INT\nVAR_IN_OUT p, q : INT; END_VAR\nVAR_INPUT v : '
        'INT; END_VAR\np := v;\nf := q;\nEND_FUNCTION\n' + MAIN % (
        'VAR a : INT; b : INT; END_VAR\na := 0;\nb := f(p := a, q := a, v := v);\nIF b = 77 THEN LOOP '
        'END_IF;'),
    # blocks that are temporary variables
    'an output written by a temporary block': FB % ('w', 'VAR_INPUT v : INT; en1 : BOOL; END_VAR\nVAR o '
        'AT %QW0 : INT; END_VAR\nIF en1 THEN o := v; END_IF;') + FB % ('outer', 'VAR_INPUT v : INT; '
        'END_VAR\nVAR_TEMP t : w; END_VAR\nt(v := v, en1 := FALSE);') + MAIN % (
        'VAR q AT %QW0 : INT; b : outer; n : INT; END_VAR\nIF n = 0 THEN q := 77; n := 1; END_IF;\n'
        'b(v := 3);\nIF q = 77 AND v = 5 THEN LOOP END_IF;'),
    'a temporary of a type that is not modelled': 'TYPE T5 : INT := 5; END_TYPE\n' + FB % (
        'B', 'VAR_INPUT v : INT; END_VAR\nVAR_TEMP m : T5; END_VAR\nVAR i : INT; END_VAR\nIF v = 1 AND '
        'm = 5 THEN LOOP END_IF;') + MAIN % 'VAR b1 : B; END_VAR\nb1(v := v);',
    # what the Trigger Detector must follow
    'an address used as a variable': MAIN % 'IF %MW5 = 77 THEN LOOP END_IF;\n%MW5 := 3;',
    'a counter under another name of its address': MAIN % (
        'VAR n AT %QW0 : INT; n2 AT %QW0 : INT; END_VAR\nn := n + 1;\nIF n2 > 3 THEN LOOP END_IF;'),
    'an input set before the call': FB % ('Copy', 'VAR_INPUT x : INT; END_VAR\nVAR_OUTPUT y : INT; '
        'END_VAR\ny := x;') + MAIN % 'VAR c : Copy; END_VAR\nc.x := v;\nc();\nIF c.y = 77 THEN LOOP END_IF;',
    'an input read from a block': FB % ('Get', 'VAR_IN_OUT p : INT; END_VAR\nVAR s AT %IW0 : INT; END_VAR\n'
        'p := s;') + MAIN % 'VAR r : Get; x : INT; END_VAR\nr(p := x);\nIF x = 77 THEN LOOP END_IF;',
    'a local of a block': FB % ('Get', 'VAR s AT %IW0 : INT; END_VAR\nVAR_OUTPUT q : INT; END_VAR\nq := '
        '0;') + MAIN % 'VAR r : Get; END_VAR\nr();\nIF r.s = 77 THEN LOOP END_IF;',
    'an output of a block in a block': FB % ('Get', 'VAR s AT %IW0 : INT; END_VAR\nVAR_OUTPUT q : INT; '
        'END_VAR\nq := s;') + FB % ('Has', 'VAR_OUTPUT o : Get; END_VAR\no();') + MAIN % (
        'VAR r : Has; END_VAR\nr();\nIF r.o.q = 77 THEN LOOP END_IF;'),
    'an output bound in the call': FB % ('Count', 'VAR_OUTPUT q : INT; END_VAR\nq := q + 1;') + MAIN % (
        'VAR c : Count; x : INT; END_VAR\nc(q => x);\nIF x > 5 THEN LOOP END_IF;'),
    'an input of a block': FB % ('Copy', 'VAR_INPUT x : INT; END_VAR\nVAR y : INT; END_VAR\ny := x;')
        + MAIN % 'VAR c : Copy; END_VAR\nc(v);\nIF c.x = 77 THEN LOOP END_IF;',
    'an address chosen later': MAIN % 'VAR s AT %I* : INT; END_VAR\nIF s = 77 THEN LOOP END_IF;',
}


@pytest.mark.parametrize('name', BOMBS)
def test_the_bomb_is_found_in_both_modes(name):
    assert verdicts(BOMBS[name], 'z3') == ['LLB', 'LLB']


SAFE = {
    'initial values of a program that never runs': INNER + MAIN % (
        'VAR b1 : B := (x := 5); END_VAR\nb1(v := v);') + (MAIN % (
            'VAR b2 : B := (x := 5, y := 7); END_VAR\nb2(v := v);')).replace('main', 'idle')
        + CONFIG % '',
    'an initial value that the outer declaration replaces': INNER + FB % (
        'A', 'VAR_INPUT v : INT; END_VAR\nVAR b1 : B := (x := 5, y := 7); END_VAR\nb1(v := v);')
        + MAIN % 'VAR a1 : A := (b1 := (x := 6)); END_VAR\na1(v := v);',
    'a global written by a block that only this POU calls': FB % ('Inc', EXT + 'g := 1;') + MAIN % (
        EXT + 'VAR_EXTERNAL b1 : Inc; END_VAR\nb1();\nIF g = 77 AND v = 1 THEN LOOP END_IF;')
        + 'VAR_GLOBAL g : INT; b1 : Inc; END_VAR',
    'an address written directly': MAIN % (
        'VAR o AT %QW0 : INT; o2 AT %QW0 : INT; END_VAR\n%QW0 := 3;\nIF v = 1 AND (o = 77 OR o <> o2) '
        'THEN LOOP END_IF;'),
    'an array far away': MAIN % (
        'VAR tab AT %QW0 : ARRAY[0..3] OF INT; x AT %QW10 : INT; END_VAR\nx := 1;\ntab[1] := v;\n'
        'IF v = 1 AND x = 77 THEN LOOP END_IF;'),
    'an address of a block that nobody calls': FB % ('w', 'VAR x AT %QW0 : INT; i : INT; END_VAR\n'
        'IF x = 77 THEN LOOP END_IF;\nx := 3;') + MAIN % ';',
    'two names of an address after a write to a part of it': MAIN % (
        'VAR a AT %MW1 : INT; b AT %MD0 : DINT; c AT %MD0 : DINT; END_VAR\na := v;\nIF v = 1 AND b <> c '
        'THEN LOOP END_IF;'),
    'a block that is declared twice and called once': FB % ('A', EXT + 'VAR_INPUT v : INT; END_VAR\nVAR '
        'i : INT; END_VAR\nIF v = 1 AND g = 77 THEN LOOP END_IF;\ng := 3;') + MAIN % (
        'VAR a1, a2 : A; END_VAR\na1(v := v);') + 'VAR_GLOBAL g : INT; END_VAR',
}


SAFE['an input with the address of a memory location'] = MAIN % (
    'VAR_INPUT x AT %MW0 : INT; END_VAR VAR y AT %MW0 : INT; END_VAR\nIF x = 75 AND y <> 75 THEN LOOP END_IF;\n'
    'y := 5;')


@pytest.mark.parametrize('name', SAFE)
def test_no_false_alarm(name, backend):
    # Z3 alone proves only part of them (UNKNOWN)
    allowed = ({'BENIGN'}, {'BENIGN', 'UNKNOWN'})[backend == 'z3']
    assert set(verdicts(SAFE[name], backend)) <= allowed


def test_a_result_written_in_two_ways_is_not_replaced():
    one = '_TMP_GT1_OUT := GT(v, 5);\n'
    other = 'i := f(v, o => _TMP_GT1_OUT);\n'
    for body, known in ((one, True), (one + one, True), (one + other, False), (other + one, False)):
        pou = parse_program(MAIN % ('VAR _TMP_GT1_OUT : BOOL; END_VAR\n' + body)).pou('main')
        assert ('_TMP_GT1_OUT' in ld_definitions(pou)) == known


# --------------------------------------------------- what the analysis loses
def test_two_globals_with_one_name_are_reported():
    other = (MAIN % 'VAR_GLOBAL k : INT; END_VAR\nk := 0;').replace('main', 'other')
    src = MAIN % 'VAR_GLOBAL k : INT; END_VAR\nk := 5;'
    assert not parse_program(src).omitted
    assert [w for w in parse_program(src + other).omitted if 'variable k of other' in w]


def test_an_address_in_a_function_is_reported():
    src = 'FUNCTION f : INT\nVAR x AT %IW0 : INT; END_VAR\nf := x;\nEND_FUNCTION\n' + MAIN % (
        'IF f() = 77 THEN LOOP END_IF;')
    assert [w for w in parse_program(src).omitted if 'x of the function f' in w]
    assert verdicts(src, 'z3') == ['UNKNOWN', 'UNKNOWN']


def test_a_block_in_an_array_is_reported():
    src = FB % ('w', 'VAR i : INT; END_VAR\nLOOP') + MAIN % 'VAR ws : ARRAY[1..2] OF w; END_VAR\nws[1]();'
    p = parse_program(src)
    assert [w for w in p.omitted if 'ws[1]()' in w]
    assert reached(p, [p.pou('main')]) == {'MAIN', 'W'}
    assert verdicts(src, 'z3') == ['UNKNOWN', 'UNKNOWN']


# --------------------------------------------------------------- what runs
def test_a_block_that_nobody_calls_does_not_run():
    p = parse_program(FB % ('w', 'VAR o AT %QW0 : INT; END_VAR\no := 1;') + MAIN % (
        'VAR w1, w2 : w; cmd AT %QW0 : INT; END_VAR\ni := cmd;'))
    assert reached(p, [p.pou('main')]) == {'MAIN'} and instance_counts(p, [p.pou('main')])('W') == 0
    assert not Locations(p).writers(p.pou('main').var('cmd'))


def test_the_only_writer_of_an_address():
    src = FB % ('w', 'VAR o AT %%QW0 : INT; END_VAR\no := 1;') + MAIN
    for calls, only in (('w1();', True), ('w1(); w2();', False), ('w1(); x := 2;', False)):
        p = parse_program(src % ('VAR w1, w2 : w; x AT %QW0 : INT; END_VAR\n' + calls))
        assert Locations(p).only_writer(p.pou('w').var('o')) == only


def test_an_instance_given_to_another_block_runs():
    p = parse_program(FB % ('w', ';') + FB % ('run', 'VAR_IN_OUT b : w; END_VAR\nb();') + MAIN % (
        'VAR w1, w2, w3 : w; r : run; END_VAR\nr(b := w1); r(w2);'))
    assert instance_counts(p, [p.pou('main')])('W') == 2


def test_the_initial_values_of_a_block_in_a_library():
    """Its own, or those of the instance in A: in a program, only those."""
    src = INNER + FB % ('A', 'VAR b1 : B := (x := 5); END_VAR\nb1();')
    for text, variants in ((src, 2), (src + MAIN % 'VAR a1 : A; END_VAR\na1();', 0)):
        assert len(build_transition_system(parse_program(text.replace('LOOP', ';')),
                                           roots=['B']).executor.variants) == variants


def test_a_global_block_called_without_declaring_it():
    p = parse_program(FB % ('w', ';') + MAIN % 'g1();' + 'VAR_GLOBAL g1 : w; END_VAR')
    assert reached(p, [p.pou('main')]) == {'MAIN', 'W'}


@pytest.mark.parametrize('argument', ['p := k', 'k'])
def test_what_the_callee_writes_in_a_parameter_comes_from_outside(argument):
    p = parse_program(FB % ('A', 'VAR_IN_OUT p : INT; END_VAR\nVAR x AT %IW0 : INT; END_VAR\np := x;')
                      + MAIN % 'VAR a1 : A; k : INT; END_VAR\na1(%s);\nIF k = 77 THEN i := 1; END_IF;' % argument)
    assert 'Input Constraints' in detect(p).categories


def test_a_shared_variable_is_listed_once():
    p = parse_program(MAIN % 'VAR_GLOBAL a : INT; END_VAR\n;' + 'VAR_GLOBAL b : INT; END_VAR\n'
                      + CONFIG % 'VAR_GLOBAL c : INT; END_VAR')
    assert sorted(v.name for v in p.shared_vars()) == ['a', 'b', 'c']


def test_a_nested_block_runs():
    p = parse_program(FB % ('w', 'VAR n : INT; END_VAR\nn := 1;') + FB % (
        'm', 'VAR_OUTPUT i : w; END_VAR\n;') + MAIN % 'VAR m1 : m; END_VAR\nm1.i();')
    assert reached(p, [p.pou('main')]) == {'MAIN', 'W'}
    assert reached(p, [p.pou('main')], stop={'W'}) == {'MAIN'}
    assert instance_counts(p, [p.pou('main')])('W') == 1
    assert A.callee(p, p.pou('m'), 'THIS^.i') is A.callee(p, p.pou('main'), 'm1.i') is p.pou('w')
    assert [(a, c, d) for a, _, c, d in build_cfg(p).calls] == [('main', 'w', 'm1.i')]


def test_how_many_instances_can_run():
    block = FB % ('w', 'VAR o AT %%QW0 : INT; END_VAR\no := 1;')
    p = parse_program(block % () + MAIN % 'VAR ws : ARRAY[1..4] OF w; END_VAR\nws[1]();')
    assert instance_counts(p, [p.pou('main')])('W') == 2                # more than one
    library = parse_program(block % ())
    assert not Locations(library).only_writer(library.pou('w').var('o'))


def test_the_inputs_of_a_standard_block():
    assert [std_inputs(b) for b in ('TON', 'SR', 'ADD')] == [['IN', 'PT'], ['S1', 'R'], []]


TWO = FB % ('B', 'VAR_IN_OUT p, q : INT; END_VAR\nVAR_INPUT v : INT; END_VAR\nVAR i : INT; END_VAR\n'
            'q := 0;\np := v;\nIF q = 75 THEN LOOP END_IF;')
ONE = FB % ('B', 'VAR_IN_OUT p : INT; END_VAR\nVAR_INPUT v : INT; END_VAR\n' + EXT + 'VAR i : INT; END_VAR\n'
            'g := 0;\np := v;\nIF g = 75 THEN LOOP END_IF;') + 'VAR_GLOBAL g, k : INT; END_VAR\n'
VIA = FB % ('Via', 'VAR_IN_OUT r, s : INT; END_VAR\nVAR_INPUT v : INT; END_VAR\nVAR b1 : B; END_VAR\n'
            'b1(p := r, q := s, v := v);')
PLACE = FB % ('B', 'VAR_IN_OUT p : INT; END_VAR\nVAR_INPUT v : INT; END_VAR\nVAR a AT %QW0 : INT; i : INT; END_VAR\n'
              'a := 0;\np := v;\nIF a = 75 THEN LOOP END_IF;')


@pytest.mark.parametrize('src,twice', [
    (TWO + MAIN % 'VAR b1 : B; a : INT; END_VAR\nb1(p := a, q := a, v := v);', True),
    (TWO + MAIN % 'VAR b1 : B; a, b : INT; END_VAR\nb1(p := a, q := b, v := v);', False),
    (TWO + VIA + MAIN % 'VAR c : Via; a : INT; END_VAR\nc(r := a, s := a, v := v);', True),
    (TWO + VIA + MAIN % 'VAR c : Via; a, b : INT; END_VAR\nc(r := a, s := b, v := v);', False),
    (TWO + VIA + VIA.replace('Via', 'Out').replace(' B;', ' Via;').replace('p := r, q := s', 'r := r, s := s')
     + MAIN % 'VAR c : Out; a : INT; END_VAR\nc(r := a, s := a, v := v);', True),
    (ONE + MAIN % (EXT + 'VAR b1 : B; END_VAR\nb1(p := g, v := v);'), True),
    (ONE + MAIN % ('VAR_EXTERNAL k : INT; END_VAR VAR b1 : B; END_VAR\nb1(p := k, v := v);'), False),
    (HOLD + FB % ('B', 'VAR_IN_OUT p : INT; h : Hold; END_VAR\nVAR_INPUT v : INT; END_VAR\nVAR i : INT; END_VAR\n'
                  'h.x := 0;\np := v;\nIF h.x = 75 THEN LOOP END_IF;') + MAIN % (
        'VAR b1 : B; h1 : Hold; END_VAR\nb1(p := h1.x, h := h1, v := v);'), True),
    (FB % ('B', 'VAR_IN_OUT p : INT; END_VAR\nVAR_INPUT v : INT; END_VAR\nVAR x, i : INT; END_VAR\n'
           'x := 0;\np := v;\nIF x = 75 THEN LOOP END_IF;') + MAIN % (
        'VAR b1 : B; END_VAR\nb1(p := b1.x, v := v);'), True),
    (FB % ('Copy', 'VAR_INPUT x : INT; END_VAR\nVAR_OUTPUT y : INT; END_VAR\ny := x;') + FB % (
        'B', 'VAR_IN_OUT p : INT; END_VAR\nVAR_INPUT v : INT; END_VAR\nVAR_EXTERNAL c : Copy; END_VAR\n'
        'VAR i : INT; END_VAR\nc();\nIF v = 75 AND p = 75 THEN LOOP END_IF;') + MAIN % (
        'VAR_EXTERNAL c : Copy; END_VAR VAR b1 : B; END_VAR\nc.x := v;\nb1(p := c.y, v := v);')
     + 'VAR_GLOBAL c : Copy; END_VAR', True),
    (PLACE + MAIN % 'VAR b1 : B; x AT %QW0 : INT; END_VAR\nb1(p := x, v := v);', True),
    (PLACE + MAIN % 'VAR b1 : B; END_VAR\nb1(p := %QW0, v := v);', True),
    (PLACE + MAIN % 'VAR b1 : B; x AT %QW1 : INT; END_VAR\nb1(p := x, v := v);', False),
    (TWO + MAIN % 'VAR b1 : B; a : ARRAY[0..3] OF INT; END_VAR\nb1(p := a[0], q := a[1], v := v);', False),
    (TWO + MAIN % 'VAR b1 : B; a AT %MW0 : ARRAY[0..3] OF INT; END_VAR\nb1(p := a[0], q := a[1], v := v);', False),
    (TWO + MAIN % 'VAR b1 : B; x AT %QW0 : INT; y AT %QW0 : INT; END_VAR\nb1(p := x, q := y, v := v);', True),
    (TWO + MAIN % 'VAR b1 : B; x AT %QW0 : INT; END_VAR\nb1(p := x, q := %QW0, v := v);', True),
    (TWO + MAIN % 'VAR b1 : B; x AT %MW0 : INT; y AT %MB0 : INT; END_VAR\nb1(p := x, q := y, v := v);', True),
    (TWO + FB % ('Unused', 'VAR b1 : B; a : INT; END_VAR\nb1(p := a, q := a);')
     + MAIN % 'VAR b1 : B; x, y : INT; END_VAR\nb1(p := x, q := y, v := v);', False),
    (ONE.replace('g := 0', 'g.low := 0').replace('IF g ', 'IF g.low ') + MAIN % (
        EXT + 'VAR b1 : B; END_VAR\nb1(p := g.high, v := v);'), False),
    (ONE.replace('g := 0', 'g.low := 0').replace('IF g ', 'IF g.low ') + MAIN % (
        EXT + 'VAR b1 : B; END_VAR\nb1(p := g.low, v := v);'), True),
    (ONE.replace('g := 0;\np := v;\nIF g = 75', 'p := v;\nFOR g := 7 TO 8 DO ; END_FOR;\nIF p = 9 AND v = 75')
     + MAIN % (EXT + 'VAR b1 : B; END_VAR\nb1(p := g, v := v);'), True),
    (FB % ('B', 'VAR_IN_OUT p : INT; END_VAR\nVAR_INPUT v : INT; END_VAR\nVAR i : INT; END_VAR\n'
           'IF p = 75 THEN LOOP END_IF;') + MAIN % 'VAR b1 : B; END_VAR\nb1(p := b1.p, v := v);', False)])
def test_a_variable_given_to_a_block_under_two_names(src, twice):
    """The block on its own does not show the bomb: the guided verdict is not benign."""
    p = parse_program(src.replace('LOOP', LOOP))
    assert ('B' in given_twice(p)) == twice
    alone, whole = verdicts(src, 'z3')
    assert not twice or alone != 'BENIGN' and whole == 'LLB'


@pytest.mark.parametrize('args,verdict', [
    ('p := a[0], q := a[0]', 'LLB'), ('p := a[i], q := A[i]', 'LLB'), ('p := a[0], q := a[1]', 'BENIGN'),
    ('p := s.m, q := s.m', 'LLB'), ('p := s.m, q := s.n', 'BENIGN'),
    ('p := a[1], q := a[1], en := half(i) = 0', 'LLB'), ('p := a[i], q := a[i], en := half(i) = 0', 'UNKNOWN'),
    ('p := a[INT_TO_DINT(i)], q := a[INT_TO_DINT(i)], en := ABS(i) = 0', 'LLB'),
    ('p := a[(i + 1) * 2], q := a[(i + 1) * 2]', 'LLB'), ('p := 0, q := 0', 'BENIGN'),
    ('p := a[TO_INT(i)], q := a[TO_INT(i)]', 'LLB'), ('p := a[i], q := i, en := half(i) = 0', 'BENIGN')])
def test_an_element_given_to_a_block_twice(args, verdict):
    src = 'TYPE T : STRUCT m, n : INT; END_STRUCT; END_TYPE\n' + TWO + (
        'FUNCTION half : INT\nVAR_INPUT x : INT; END_VAR\nhalf := x / 2;\nEND_FUNCTION\n') + MAIN % (
        'VAR b1 : B; a : ARRAY[0..3] OF INT; s : T; END_VAR\nb1(%s, v := v);' % args)
    assert verdicts(src, 'z3')[1] == verdict


@pytest.mark.parametrize('args', [
    'p := a[next(k)], q := a[next(k)]', 'p := a[k_TO_next(k)], q := a[k_TO_next(k)]',
    'p := a[k], v := STEP_TO_INT(k), q := a[k]', 'p := r^, v := next(r), q := r^', 'p := r^.m, v := next(r), q := r^.m', 'p := a[k], v := next(k), q := a[k]', 'p := a[k + 1], v := next(k), q := a[k + 1]',
    'p := a[unknown()], q := a[unknown()]', 'p := a[next(k)].m, q := a[next(k)].m', 'p := a[k].m, v := next(k), q := a[k].m',
    'p := a[s.k], v := next(s.k), q := a[s.k]', 'p := a[k], v := next(k, go), q := a[k]'])
def test_two_elements_with_the_same_name(args):
    function = ('FUNCTION next : INT\nVAR_IN_OUT k : INT; END_VAR\nVAR_INPUT c : BOOL := TRUE; END_VAR\n'
                'IF c THEN k := k + 1; END_IF;\nnext := k;\nEND_FUNCTION\n')
    src = (function + function.replace('next', 'k_TO_next') +
           'FUNCTION_BLOCK Two\nVAR_IN_OUT p, q : INT; END_VAR\nVAR_INPUT v : INT; END_VAR\nVAR i : INT; END_VAR\n'
           'IF p = 75 AND q = 76 THEN LOOP END_IF;\nEND_FUNCTION_BLOCK\n') + MAIN % (
        'VAR b1 : Two; k : INT; a : ARRAY[0..30] OF INT; r : POINTER TO INT; END_VAR\nk := 0;\nb1(%s);' % args)
    assert verdicts(src, 'z3')[1] == 'LLB'


def test_a_parameter_at_the_address_of_another_variable():
    src = FB % ('B', 'VAR_INPUT x AT %QW0 : INT; END_VAR\nVAR y AT %QW0 : INT; i : INT; END_VAR\n'
                'y := 3;\nIF x = 75 THEN LOOP END_IF;') + MAIN % 'VAR b1 : B; END_VAR\nb1(x := v);'
    assert verdicts(src, 'z3') == ['BENIGN', 'BENIGN']


def test_a_library_or_a_block_without_loops_given_a_variable_twice():
    call = 'VAR b1 : B; a : INT; END_VAR\nb1(p := a, q := a, v := %s);'
    library = TWO + FB % ('C', 'VAR_INPUT v : INT; END_VAR\n' + call % 'v')
    assert verdicts(library, 'z3', scope='program') == ['UNKNOWN', 'UNKNOWN']
    assert verdicts(TWO.replace('LOOP', 'i := 1;') + MAIN % (call % 'v'), 'z3') == ['BENIGN', 'BENIGN']


def test_blocks_that_call_each_other():
    src = FB % ('A', 'VAR_IN_OUT p : INT; END_VAR\nVAR_EXTERNAL b1 : B; END_VAR\nb1(p := p);') + FB % (
        'B', 'VAR_IN_OUT p : INT; END_VAR\nVAR_EXTERNAL a1 : A; END_VAR\na1(p := p);')
    p = parse_program(src + 'VAR_GLOBAL a1 : A; b1 : B; END_VAR')
    assert not given_twice(p)


def test_the_advice_for_a_variable_with_two_names():
    src = TWO + MAIN % 'VAR b1 : B; a : INT; END_VAR\nb1(p := a, q := a, v := v);'
    for text, kw, advice in ((src, {}, '(use --mode standalone)'),
                             (src, {'mode': 'standalone', 'standalone_scope': 'pou'}, '(use --standalone-scope program)'),
                             (src.replace('PROGRAM', 'FUNCTION_BLOCK'), {}, None)):
        p = parse_program(text.replace('LOOP', LOOP).replace('IF q = 75', 'IF q = 75 AND v = 3'))
        cfg = build_cfg(p)
        r = verify(p, cfg, detect(p, cfg), backend='z3', **{'mode': 'guided', **kw})
        found = [w for w in r.warnings if 'under two names' in w]
        assert r.verdict == 'UNKNOWN' and len(found) == 1
        assert advice in found[0] if advice else '(use' not in found[0]


@pytest.mark.parametrize('one,two,same', [
    ('a', 'a', True), ('a', 'ab', False), ('a.x', 'a', True), ('a.x', 'a.y', False), ('a[1]', 'a[1]', True),
    ('a[1]', 'a[2]', False), ('a[1]', 'a[i]', True), ('a[i]', 'a[j]', True), ('a[1].x', 'a[1].y', False),
    ('a[1, 2]', 'a[1, 3]', False), ('a[1][2]', 'a[1, 2]', True), ('a[i].x', 'a[j].y', False),
    ('a[i].x', 'a[1].x', True), ('a[f(1, 2)].x', 'a[3].y', False), ('%QX0.1', '%QX0', False), ('a[b[1]].x', 'a[2].y', False),
    ('a[b[1], 3]', 'a[2, 4]', False), ('a[1]', 'a', True), ('%QW1', '%QW10', False), ('p^.x', 'p.x', True)])
def test_places_with_something_in_common(one, two, same):
    x, y = (_place(parse_program('PROGRAM m\nk := %s;\nEND_PROGRAM' % t).pous[0].body[0].value) for t in (one, two))
    assert _same_place(x, [y]) == same


def test_a_library_has_no_program_to_verify():
    src = FB % ('A', 'VAR_INPUT v : INT; END_VAR\nVAR i : INT; END_VAR\nIF v = 75 THEN LOOP END_IF;')
    assert verdicts(src, 'z3', scope='program') == ['LLB', 'LLB']


def test_a_part_of_a_configuration_that_is_not_modelled():
    src = MAIN % ';' + CONFIG % 'VAR_GLOBAL g : INT; END_VAR'
    assert not parse_program(src).omitted
    p = parse_program(src.replace('WITH t : main', 'WITH t : main(v := g)'))
    assert [w for w in p.omitted if 'connections of the program one' in w]


def test_an_address_of_a_temporary_variable():
    p = parse_program(FB % ('A', 'VAR_TEMP x AT %IW0 : INT; END_VAR\n;'))
    assert [w for w in p.omitted if 'x of the function block A has an address' in w]


@pytest.mark.parametrize('body,names', [
    ('b := x > 5; x := 0; IF b THEN n := 1; END_IF;', {'B'}),
    ('b := x > 5; tab[x] := 0; c := tab[1] = 2; tab[1] := 3; IF b AND c THEN n := 1; END_IF;', {'C'}),
    ('c := x > 5; b := c; c := x > 5; IF b THEN n := 1; END_IF;', set()),
    ('c := x > 5; b := c; x := 0; c := x > 5; IF b THEN n := 1; END_IF;', {'C'}),
    ('b := x > 5; c := b AND x > 3; d := c AND x > 1; e := d AND b; x := 0; IF e THEN n := 1; END_IF;',
     {'B', 'C', 'D'}),
    ('b := rs[1].q = 5; rs[n].q := 0; IF b THEN n := 1; END_IF;', {'B'}),
    ('b := NOT (x > 5); x := 0; IF b THEN n := 1; END_IF;', {'B'}),
    ('b := tab[x] = 5; x := 0; IF b THEN n := 1; END_IF;', {'B'}),
    ('b := MAX(x, 1) = 5; x := 0; IF b THEN n := 1; END_IF;', {'B'}),
    ('b := inc(p := x) > 3 AND x = 5; IF b THEN n := 1; END_IF;', {'B'}),
    ('b := n > lim; r(p := x); IF b THEN n := 1; END_IF;', set()),
    ('b := h.o.q = 5; h(); IF b THEN n := 1; END_IF;', {'B'}),
    ('b := h.o.q = 5; h.o(p := n); IF b THEN n := 1; END_IF;', {'B'}),
    ('b := h.o.q = 5; h.z := 1; IF b THEN n := 1; END_IF;', set()),
    ('b := q1 = 5; q2 := 0; IF b THEN n := 1; END_IF;', {'B'}),
    ('b := q1 = 5; %QW0 := 0; IF b THEN n := 1; END_IF;', {'B'}),
    ('b := q1 = 5; %QW1 := 0; IF b THEN n := 1; END_IF;', set()),
    ('b := %QW0 = 5; q1 := 0; IF b THEN n := 1; END_IF;', {'B'}),
    ('b := q1 = 5; r(p := n); IF b THEN n := 1; END_IF;', {'B'}),
    ('b := x > 5; IF b THEN n := 1; END_IF; x := 0;', set()),
    ('b := x > 5; c := b; x := 0; IF c THEN n := 1; END_IF;', {'B'}),
    ('b := x > 5; IF b THEN x := 0; END_IF; IF b THEN n := 1; END_IF;', {'B'}),
    ('WHILE n < 5 DO b := x > 5; IF b THEN n := 1; END_IF; x := 0; END_WHILE;', {'B'}),
    ('b := x > 5; r(p := x); IF b THEN n := 1; END_IF;', {'B'}),
    ('b := x > 5; r(p := n); IF b THEN n := 1; END_IF;', set()),
    ('b := g > 5; r(p := n); IF b THEN n := 1; END_IF;', {'B'}),
    ('b := r.q > 5; r(p := n); IF b THEN n := 1; END_IF;', {'B'}),
    ('b := x > 5; t(IN := b, ET => x); IF b THEN n := 1; END_IF;', {'B'}),
    ('b := x > 5; FOR x := 1 TO 3 DO n := 1; END_FOR; IF b THEN n := 1; END_IF;', {'B'})])
def test_definitions_that_do_not_hold_any_more(body, names):
    src = FB % ('R', 'VAR_IN_OUT p : INT; END_VAR\nVAR_OUTPUT q : INT; END_VAR\nq := p;') + FB % (
        'H', 'VAR_OUTPUT o : R; z : INT; END_VAR\n;') + (
        'FUNCTION inc : INT\nVAR_IN_OUT p : INT; END_VAR\np := p + 1;\ninc := p;\nEND_FUNCTION\n')
    p = parse_program(src + MAIN % (
        EXT + 'VAR_EXTERNAL lim : INT; END_VAR\nVAR x, n : INT; b, c, d, e : BOOL; r : R; t : TON; h : H; '
        'tab : ARRAY[0..3] OF INT; rs : ARRAY[0..3] OF R; END_VAR\nVAR q1 AT %QW0 : INT; q2 AT %QW0 : INT; END_VAR\n' + body)
        + 'VAR_GLOBAL g : INT; END_VAR\nVAR_GLOBAL CONSTANT lim : INT := 5; END_VAR')
    pou = p.pou('main')
    defs = with_earlier_values(pou, p, ld_definitions(pou))
    assert {k for k, e in defs.items() if '@' in str(e)} == names


def test_a_definition_with_its_own_name():
    p = parse_program(MAIN % 'VAR_TEMP b : BOOL := TRUE; END_VAR\nb := b AND v = 75;\nIF b THEN i := 1; END_IF;')
    first = detect(p).triggers[0]
    assert str(first.path_condition) == 'b@b AND (v = 75)'


def test_a_long_chain_of_definitions():
    n = 3000
    p = parse_program(MAIN % ('VAR x : INT; %s : BOOL; END_VAR\nb0 := x = 5;\n%s\nx := 0;\nIF b%d THEN i := 1; END_IF;'
                              % (', '.join('b%d' % k for k in range(n)), '\n'.join(
                                  'b%d := b%d;' % (k, k - 1) for k in range(1, n)), n - 1)))
    pou = p.pou('main')
    defs = with_earlier_values(pou, p, ld_definitions(pou))
    assert str(defs['B0']) == '(x@b0 = 5)' or str(defs['B0']) == 'x@b0 = 5'
    assert detect(p).info


def test_a_condition_on_an_earlier_value():
    body = ('VAR n : INT; old, x : BOOL; END_VAR\nold := v = 75;\nv := 0;\nx := go;\nold2 := x;\nx := NOT x;\n'
            'IF old AND i > 2 THEN n := 1; IF x AND NOT old2 THEN LOOP END_IF; END_IF;\ni := i + 1;')
    p = parse_program((MAIN % body).replace('old, x', 'old, old2, x').replace('LOOP', LOOP))
    found = detect(p).triggers
    first = min(found, key=lambda t: t.line)
    assert {'Input Constraints', 'State Dependencies'} <= set(first.categories)
    assert 'v@old = 75' in [str(a) for a in first.atoms] and first.loops


@pytest.mark.parametrize('body,found', [
    ('IF b THEN b := FALSE; IF NOT b AND v = 75 THEN i := 1; END_IF; END_IF;', {'b', 'v = 75'}),
    ('IF b AND NOT b THEN i := 1; END_IF;', set()),
    ('IF go THEN IF v = 75 AND FALSE THEN i := 1; END_IF; END_IF;', set()),
    ('old := v = 75; v := 0; IF old THEN old := v = 75; IF NOT old THEN i := 1; END_IF; END_IF;',
     {'v@old = 75', 'v@old <> 75'})])
def test_a_condition_that_looks_impossible(body, found):
    p = parse_program(MAIN % ('VAR b, old : BOOL; END_VAR\n' + body))
    assert {str(a) for t in detect(p).triggers for a in t.atoms} == found


def test_a_boolean_that_only_a_loop_sets_can_be_the_one_of_the_previous_scan():
    p = parse_program(MAIN % 'VAR k : INT; B : BOOL; END_VAR\nFOR k := 1 TO v DO b := v > 3; END_FOR;\n'
                             'IF b THEN i := 1; END_IF;')
    (t,) = detect(p).triggers
    assert str(t.path_condition) == '(v > 3) OR B@previous' and t.categories == ['State Dependencies']


@pytest.mark.parametrize('klass,body', [
    ('VAR_IN_OUT', 'n1(other := n2);\nn2(other := n1);'), ('VAR_IN_OUT', 'n1(other := n1);'),
    ('VAR_INPUT', 'n1.other := n2;\nn2.other := n1;\nn1();'), ('VAR_INPUT', 'c(b1 := c);')])
def test_a_block_that_gets_a_block_of_its_type(klass, body):
    p = parse_program(COPY + FB % ('Node', klass + ' other : Node; END_VAR\nVAR_OUTPUT y : INT; END_VAR\ny := other.y + 1;')
                      + FB % ('O', 'VAR_INPUT b1 : Copy; END_VAR\nVAR_OUTPUT y : INT; END_VAR\ny := b1.y;')
                      + MAIN % ('VAR n1, n2 : Node; c : O; END_VAR\n%s\nIF n1.y = v THEN i := 1; END_IF;' % body))
    assert max(k.count('.') for k in detect(p).info['main'].tags) == 4


def test_blocks_that_hold_each_other_are_quick():
    types = ''.join(FB % ('T%d' % i, 'VAR_IN_OUT a, b : T%d; END_VAR\nVAR_OUTPUT y : INT; END_VAR\ny := a.y + b.y;' % (
        (i + 1) % 6)) for i in range(6))
    p = parse_program(types + MAIN % ('VAR %s END_VAR\n%s' % (
        ' '.join('n%d : T%d;' % (i, i) for i in range(6)),
        '\n'.join('n%d(a := n%d, b := n%d);' % (i, (i + 1) % 6, (i + 1) % 6) for i in range(6)))))
    start = time.perf_counter()
    detect(p)
    assert time.perf_counter() - start < 5


@pytest.mark.parametrize('first,cond', [
    ('c.s.m := v;', 'd.s.m = 75'), ('c.cs[1].x := v;', 'd.cs[1].x = 75')])
def test_the_copy_of_a_block_with_a_structure(first, cond):
    src = ('TYPE T : STRUCT m, n : INT; END_STRUCT; END_TYPE\n' + COPY + FB % (
        'D', 'VAR_INPUT s : T; x : INT; END_VAR\nVAR cs : ARRAY[0..3] OF Copy; END_VAR\n;') + MAIN % (
        'VAR c, d : D; END_VAR\n%s\nd := c;\nIF %s THEN LOOP END_IF;' % (first, cond)))
    assert verdicts(src, 'z3') == ['LLB', 'LLB']


def test_the_member_of_a_block_given_to_one_of_its_type():
    p = parse_program(FB % ('Node', 'VAR_IN_OUT other : Node; END_VAR\nVAR_OUTPUT y : INT; END_VAR\ny := 1;') + MAIN % (
        'VAR n1, n2 : Node; END_VAR\nn2.y := v;\nn1(other := n2);\nIF n1.other.y = 75 THEN i := 1; END_IF;'))
    (t,) = detect(p).triggers
    assert 'Input Constraints' in t.categories


def test_the_variables_of_a_function_are_not_kept():
    p = parse_program('FUNCTION f : INT\nVAR n : INT; END_VAR\nn := n + 1;\nf := n;\nEND_FUNCTION\n'
                      'VAR_GLOBAL n : INT; END_VAR')
    assert not detect(p).info['f'].state_vars


def test_an_input_and_its_earlier_value_are_two():
    p = parse_program('PROGRAM main\nVAR_INPUT a, b, door : BOOL; x, y : INT; END_VAR\nVAR k : INT; s, was, up : BOOL; '
                      'END_VAR\ns := a;\nwas := s;\ns := b;\nIF s AND NOT was AND door THEN k := 1; END_IF;\n'
                      'up := x < y;\nx := 1;\nIF up AND x < y THEN k := 2; END_IF;\nEND_PROGRAM')
    assert [t.categories for t in detect(p).triggers] == [['Input Permutations']] * 2


@pytest.mark.parametrize('body', [
    'FOR k := 1 TO 3 DO d := v = 75; END_FOR;', 'WHILE k < 3 DO d := v = 75; k := k + 1; END_WHILE;'])
def test_a_comparison_in_a_loop(body):
    p = parse_program(MAIN % ('VAR k : INT; d : BOOL; END_VAR\n%s\nIF d THEN i := 1; END_IF;' % body))
    assert 'Input Constraints' in detect(p).categories


@pytest.mark.parametrize('decls,body,state', [
    ('n : INT;', 'FOR k := 1 TO 3 DO n := g; END_FOR;\nk := n;', set()),
    ('n : INT;', 'FOR k := 3 TO 1 DO n := g; END_FOR;\nk := n;', {'N'}),
    ('n : INT;', 'FOR k := 1 TO 3 BY -1 DO n := g; END_FOR;\nk := n;', {'N'}),
    ('c : CTU;', 'c.PV := 3;\nc(CU := go);\nk := c.PV;', set()),
    ('n : INT;', 'FOR k := 1 TO g DO n := g; END_FOR;\nk := n;', {'N'}),
    ('a AT %Q* : INT; b AT %Q* : INT;', 'b := a + 1;', set()),
    ('a AT %QW0 : INT; b AT %QW0 : INT;', 'b := a + 1;', {'A', 'B', 'G'}),
    ('', '%QW0 := g + 1;', {'G', '%QW0'}),
    ('', '%QW1 := %QW1 + 1;', {'%QW1'}),
    ('n : INT; r : R;', 'r(p := n);', set()),
    ('c : CTU;', 'c(go, FALSE, 5);\nIF c.PV > 5 THEN k := 1; END_IF;\nc.PV := 7;', set()),
    ('c : CTU;', 'c(CU := go);\nIF c.PV > 5 THEN k := 1; END_IF;', set()),
    ('n : INT; r, s : R;', 'r(p := n);\ns := r;\nIF r.q > 5 THEN k := 1; END_IF;', set()),
    ('c : CTU;', 'c(CU := go);\nIF c.PV > 5 THEN k := 1; END_IF;\nc.PV := 3;', {'C.PV'}),
    ('n : INT; w : W;', 'w(p := n);', {'N'}),
    ('n : INT; r : R;', 'r(p := n, EN := go);\nIF r.ENO THEN n := r.q; END_IF;', {'N', 'R.Q'}),
    ('n : INT; r : R;', 'r(p := n);\nn := r.q;', {'N'}),
])
def test_the_values_kept_from_the_previous_scan(decls, body, state):
    p = parse_program(FB % ('R', 'VAR_IN_OUT p : INT; END_VAR\nVAR_OUTPUT q : INT; END_VAR\nq := p;')
                      + FB % ('W', 'VAR_IN_OUT p : INT; END_VAR\np := p + 1;') + MAIN % (
                          EXT + 'VAR %s k : INT; END_VAR\n%s' % (decls, body))
                      + 'VAR_GLOBAL g AT %QW0 : INT; END_VAR')
    assert detect(p).info['main'].state_vars == state


def test_a_standard_block_inside_another_one():
    """A condition that only activates standard blocks is not suspicious."""
    src = FB % ('M', 'VAR_OUTPUT t1 : TON; w1 : W; END_VAR\n;') + FB % ('W', ';') + MAIN % (
        'VAR m1 : M; END_VAR\nIF v = 75 THEN m1.%s(); END_IF;')
    assert [detect(parse_program(src % n)).suspicious for n in ('t1', 'w1')] == [False, True]


def test_the_name_of_a_call():
    """An instance comes before a POU with its name, not before a function."""
    p = parse_program(FB % ('B', ';') + FB % ('Has', 'VAR b1 : B; END_VAR\n;') + 'FUNCTION f : INT\nf := 1;\n'
                      'END_FUNCTION\nPROGRAM one\n;\nEND_PROGRAM\nPROGRAM ton1\n;\nEND_PROGRAM\n' + MAIN % (
                          'VAR one : B; ton1 : TON; f : INT; h : Has; tab : ARRAY[0..1] OF B; END_VAR\n;'))
    main = p.pou('main')
    found = [A.callee(p, main, n) for n in ('one', 'ton1', 'f', 'h.b1', 'tab[1]', 'h.x', 'ADD')]
    assert [x and x.name for x in found] == ['B', None, 'f', 'B', 'B', None, None]


def test_what_the_callee_changes():
    p = parse_program(FB % ('deep', 'VAR_IN_OUT a, b, c : INT; END_VAR\na := b;') + FB % (
        'mid', 'VAR_IN_OUT p, q, r : INT; END_VAR\nVAR d : deep; END_VAR\nd(p, c := r, b := q);\n'
        'd(TRUE, EN := q);') + MAIN % ('VAR m : mid; fs : ARRAY[0..1] OF mid; x, y, z, k : INT; END_VAR\n'
                                      'm(p := x, q := y, r := z);\nfs[1](p := k);\n__TRY i := 1; __CATCH(e) '
                                      'i := 2; __ENDTRY;'))
    assert A.written_names(p.pou('mid'), p) == {'D', 'P'}
    assert A.written_names(p.pou('main'), p) == {'M', 'FS', 'X', 'K', 'I', 'E'}


@pytest.mark.parametrize('one,two,shared', [
    ('%QW0 : ARRAY[0..3] OF INT', '%QW3 : INT', True), ('%QW0 : ARRAY[0..3] OF INT', '%QW4 : INT', False),
    ('%MB0 : ARRAY[0..3] OF INT', '%MW3 : INT', True), ('%MB0 : ARRAY[0..3] OF INT', '%MW4 : INT', False),
    ('%QX0.6 : ARRAY[0..3] OF BOOL', '%QX1.0 : BOOL', True),
    ('%QX0.0 : ARRAY[0..7] OF BOOL', '%QX1.0 : BOOL', False),
    ('%QW0 : ARRAY[0..3] OF Thing', '%QW90 : INT', True), ('%Q* : INT', '%Q* : INT', False),
    ('%QW2 : INT', '%QW2 : INT', True)])
def test_the_end_of_an_array(one, two, shared):
    a, b = parse_program('PROGRAM main\nVAR a AT ' + one + '; b AT ' + two
                         + '; END_VAR\n;\nEND_PROGRAM').pous[0].vars
    places = AddressMap()
    places.add(a, 'a')
    places.add(b, 'b')
    assert [x for x, _ in places.find(a)] == ['a', 'b'][:1 + shared]


def test_a_long_array_has_no_end():
    """Its bytes are not listed one by one."""
    decl = parse_program('PROGRAM main\nVAR a AT %QW0 : ARRAY[0..999999999] OF INT; END_VAR\n;\nEND_PROGRAM'
                         ).pous[0].vars[0]
    places = AddressMap()
    places.add(decl, 'a')
    assert places.open and len(places.cells) == 1


def test_a_temporary_variable_of_an_unknown_type_can_hold_any_value():
    p = parse_program(FB % ('w', 'VAR s : Thing; n : INT; END_VAR\nn := s;')
                      + MAIN % 'VAR_TEMP w1 : w; END_VAR\nw1();')
    kinds = build_transition_system(p).executor.kinds
    assert (kinds['MAIN.W1.S'], kinds['MAIN.W1.N']) == ('input', 'temp')


# ------------------------------------------------- names of the free values
SITES = {
    'three statements on a line': (
        'IF v = 1 THEN c := 3; ELSE b := TRUE; END_IF; IF c = 77 AND b THEN i := 1; END_IF;',
        'VAR b AT %MX2.0 : BOOL; c AT %MW1 : INT; END_VAR\n', ''),
    'a block called in two branches': (
        'IF v = 1 THEN t1(n := 1); ELSE t1(n := 2); END_IF;\nt1(n := 3);\ni := t1.q;', 'VAR t1 : Try; END_VAR\n',
        FB % ('Try', 'VAR_INPUT n : INT; END_VAR\nVAR_OUTPUT q : INT; END_VAR\n__TRY q := n; __CATCH q := '
              '10 * n; __ENDTRY;')),
    'a function that is called twice and skips a statement': (
        'i := Try(v) + Try(1) + Try(1);', '', 'FUNCTION Try : INT\nVAR_INPUT n : INT; END_VAR\nIF n = 1 THEN\n'
        '__TRY Try := n; __CATCH Try := 10 * n; __ENDTRY;\nEND_IF;\nEND_FUNCTION\n'),
    'a block in a block called twice': (
        'o1(n := v);\ni := o1.q;\no1(n := 1);\ni := 100 * i + o1.q;', 'VAR o1 : Outer; END_VAR\n',
        FB % ('Try', 'VAR_INPUT n : INT; END_VAR\nVAR_OUTPUT q : INT; END_VAR\nIF n = 1 THEN\n__TRY q := n; '
              '__CATCH q := 10 * n; __ENDTRY;\nEND_IF;') + FB % ('Outer', 'VAR_INPUT n : INT; END_VAR\nVAR_OUTPUT q : INT; '
              'END_VAR\nVAR t1 : Try; END_VAR\nt1(n := n);\nq := t1.q;')),
    'a function called twice in a statement': (
        'IF go THEN i := Try(1); END_IF;\ni := Try(2) + Try(3);', '',
        'FUNCTION Try : INT\nVAR_INPUT n : INT; END_VAR\n__TRY Try := n; __CATCH Try := 10 * n; __ENDTRY;\n'
        'END_FUNCTION\n')}


@pytest.mark.parametrize('name', SITES)
def test_the_simulation_reads_the_same_free_values(name):
    """It skips the branches not taken: the names must not depend on them."""
    body, decls, before = SITES[name]
    p = parse_program(before + MAIN % (decls + body))
    ts = build_transition_system(p, memory='program')
    free = sorted(n for n in ts.inputs if n.startswith('__') and n != '__DT')
    assert len(free) == len(set(free)) >= 2
    for v in (0, 1):
        for bits in range(2 ** len(free)):
            step = {n: bool(bits >> k & 1) if ts.inputs[n].sort.is_bool else 77 * (bits >> k & 1)
                    for k, n in enumerate(free)}
            step.update({'MAIN.V': v, 'MAIN.GO': bool(v), '__DT': 0})
            env = {sym.val: step.get(n, 0) for n, sym in ts.inputs.items()}
            env.update((sym.val, init.val) for sym, init in ts.states.values())
            got = simulate(p, [step])[0].values['MAIN.I']
            assert got == evaluate(ts.values['MAIN.I'], env), (v, step)


def test_an_error_in_an_argument_is_not_caught_by_the_function():
    f = ('FUNCTION f : INT\nVAR_INPUT n : INT; END_VAR\n__TRY f := n; __CATCH f := 9; __ENDTRY;\n'
         'END_FUNCTION\n')
    p = parse_program(f + MAIN % 'i := f(5 / v);')
    ts = build_transition_system(p, faults='code')
    assert [k for k in ts.faults if k.startswith('main')] and not ts.exceptions
