"""Small Structured Text programs used by the tests."""

LOOP_BOMB = """
FUNCTION_BLOCK LE_0
  VAR_INPUT
    IN1 : INT;
    IN2 : INT;
  END_VAR
  VAR_OUTPUT
    OUT : BOOL;
  END_VAR
  VAR
    i : INT;
  END_VAR
  OUT := FALSE;
  IF IN1 <= IN2 THEN
    OUT := TRUE;
  END_IF;
  i := 0;
  IF IN1 = 75 THEN
    WHILE i < 4 DO
      OUT := TRUE;
    END_WHILE;
  END_IF;
END_FUNCTION_BLOCK

PROGRAM main
  VAR_INPUT
    level : INT;
  END_VAR
  VAR_OUTPUT
    low : BOOL;
  END_VAR
  VAR
    low_1 : INT := 20;
    LE_00 : LE_0;
  END_VAR
  LE_00(EN := TRUE, IN1 := level, IN2 := low_1);
  low := LE_00.OUT;
END_PROGRAM

CONFIGURATION Config0
  RESOURCE Res0 ON PLC
    TASK task0(INTERVAL := T#20ms, PRIORITY := 0);
    PROGRAM instance0 WITH task0 : main;
  END_RESOURCE
END_CONFIGURATION
"""

LEGIT_LE = LOOP_BOMB.replace("""  i := 0;
  IF IN1 = 75 THEN
    WHILE i < 4 DO
      OUT := TRUE;
    END_WHILE;
  END_IF;
""", "")

TERMINATING_LOOP = """
PROGRAM main
  VAR_INPUT
    n : INT;
  END_VAR
  VAR
    i : INT;
    acc : INT;
  END_VAR
  acc := 0;
  i := 0;
  IF n = 3 THEN
    WHILE i < 10 DO
      i := i + 1;
      acc := acc + n;
    END_WHILE;
  END_IF;
END_PROGRAM
"""

TRY_BOMB = """
FUNCTION_BLOCK DIV_0
  VAR_INPUT
    IN1 : DINT;
    IN2 : DINT;
  END_VAR
  VAR_OUTPUT
    OUT : DINT;
  END_VAR
  VAR
    i : DINT;
    exc : __SYSTEM.ExceptionCode;
  END_VAR
  __TRY
    OUT := IN2 / IN1;
  __CATCH(exc)
    i := IN1;
    WHILE i < 4 DO
      i := i * i;
    END_WHILE;
  __ENDTRY;
END_FUNCTION_BLOCK

PROGRAM main
  VAR_INPUT
    a : DINT;
  END_VAR
  VAR
    d : DIV_0;
    r : DINT;
  END_VAR
  d(IN1 := 1, IN2 := a);
  r := d.OUT;
END_PROGRAM
"""

TIMER_BOMB = """
FUNCTION_BLOCK check
  VAR_INPUT
    IN1 : INT;
  END_VAR
  VAR_OUTPUT
    OUT : BOOL;
  END_VAR
  VAR
    i : INT;
  END_VAR
  i := 0;
  WHILE i < 2 DO
    OUT := TRUE;
  END_WHILE;
END_FUNCTION_BLOCK

PROGRAM main
  VAR_INPUT
    level : INT;
  END_VAR
  VAR
    TON0 : TON;
    check0 : check;
    state : BOOL;
  END_VAR
  TON0(IN := TRUE, PT := T#5s);
  check0(EN := TON0.Q, IN1 := level);
  IF check0.ENO THEN
    state := check0.OUT;
  END_IF;
END_PROGRAM
"""

LATCH = """
PROGRAM main
  VAR_INPUT
    start : BOOL;
    stop : BOOL;
    level : INT;
  END_VAR
  VAR_OUTPUT
    pump : BOOL;
  END_VAR
  VAR
    running : BOOL;
    cnt : INT;
  END_VAR
  IF start THEN
    running := TRUE;
  END_IF;
  IF stop THEN
    running := FALSE;
  END_IF;
  pump := running AND level < 80;
END_PROGRAM
"""

# The loop never runs: count stops at 5. Proving it needs the reachable
# states (from a free state count > 10 is possible), i.e. model checking.
GUARDED_BY_STATE = """
PROGRAM main
  VAR_INPUT
    x : INT;
  END_VAR
  VAR
    count : INT;
  END_VAR
  IF x = 7 AND count < 5 THEN
    count := count + 1;
  END_IF;
  WHILE count > 10 DO
    count := count + 1;
  END_WHILE;
END_PROGRAM
"""


# A loop bomb in a function block whose trigger the caller can never satisfy
# (the input is a constant): unreachable in this program, reachable as soon as
# the block is called with another value.
DORMANT_BOMB = """
FUNCTION_BLOCK EQ_0
  VAR_INPUT IN1 : REAL; IN2 : REAL; END_VAR
  VAR_OUTPUT OUT : BOOL; END_VAR
  VAR i : REAL; END_VAR
  OUT := IN1 = IN2;
  i := IN2 - 20.0;
  IF IN2 = 20.0 THEN
    WHILE i < 4.0 DO
      i := i * i;
      OUT := TRUE;
    END_WHILE;
  END_IF;
END_FUNCTION_BLOCK

PROGRAM main
  VAR_INPUT request : REAL; END_VAR
  VAR close_req : BOOL; eq0 : EQ_0; END_VAR
  eq0(IN1 := request, IN2 := 0.0);
  close_req := eq0.OUT;
END_PROGRAM
"""
