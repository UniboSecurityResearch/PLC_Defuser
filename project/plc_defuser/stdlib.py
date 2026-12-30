"""Catalogue of the IEC 61131-3 standard function blocks (their outputs are
known without user code; conditions that only activate them are not
suspicious), plus the retentive timer TONR of some vendors, and the names of
the inputs of the standard functions."""

import re

# blocks of TIA Portal with the same behaviour
SIEMENS_FBS = {'TON_TIME': 'TON', 'TOF_TIME': 'TOF', 'TP_TIME': 'TP', 'TONR_TIME': 'TONR',
               'TON_LTIME': 'TON', 'TOF_LTIME': 'TOF', 'TP_LTIME': 'TP', 'TONR_LTIME': 'TONR',
               'CTU_INT': 'CTU', 'CTD_INT': 'CTD', 'CTUD_INT': 'CTUD'}
TIMER_FBS = {'TON', 'TOF', 'TP', 'TONR', 'RTC'}
COUNTER_FBS = {'CTU', 'CTD', 'CTUD', 'CTU_DINT', 'CTD_DINT', 'CTUD_DINT', 'CTU_LINT',
               'CTD_LINT', 'CTUD_LINT', 'CTU_UDINT', 'CTD_UDINT', 'CTUD_UDINT',
               'CTU_ULINT', 'CTD_ULINT', 'CTUD_ULINT'}
LATCH_FBS = {'SR', 'RS', 'SEMA'}
EDGE_FBS = {'R_TRIG', 'F_TRIG'}
STANDARD_FBS = TIMER_FBS | COUNTER_FBS | LATCH_FBS | EDGE_FBS

_TIMER_MEMBERS = {'Q': 'BOOL', 'ET': 'TIME', 'IN': 'BOOL', 'PT': 'TIME'}
STD_FB_MEMBERS = {
    'TON': _TIMER_MEMBERS, 'TOF': _TIMER_MEMBERS, 'TP': _TIMER_MEMBERS,
    'TONR': dict(_TIMER_MEMBERS, R='BOOL'),
    'RTC': {'Q': 'BOOL', 'CDT': 'DT', 'IN': 'BOOL', 'PDT': 'DT'},
    'CTU': {'Q': 'BOOL', 'CV': 'INT', 'CU': 'BOOL', 'R': 'BOOL', 'PV': 'INT'},
    'CTD': {'Q': 'BOOL', 'CV': 'INT', 'CD': 'BOOL', 'LD': 'BOOL', 'PV': 'INT'},
    'CTUD': {'QU': 'BOOL', 'QD': 'BOOL', 'CV': 'INT', 'CU': 'BOOL', 'CD': 'BOOL',
             'R': 'BOOL', 'LD': 'BOOL', 'PV': 'INT'},
    'R_TRIG': {'Q': 'BOOL', 'CLK': 'BOOL'}, 'F_TRIG': {'Q': 'BOOL', 'CLK': 'BOOL'},
    'SR': {'Q1': 'BOOL', 'S1': 'BOOL', 'R': 'BOOL'},
    'RS': {'Q1': 'BOOL', 'S': 'BOOL', 'R1': 'BOOL'},
    'SEMA': {'BUSY': 'BOOL', 'CLAIM': 'BOOL', 'RELEASE': 'BOOL'},
}
STD_FB_OUTPUTS = {'Q', 'ET', 'CV', 'Q1', 'QU', 'QD', 'CDT', 'BUSY'}
# names that other editors (CODESYS, IEC 61131-3 2nd edition) give to the same inputs
FB_INPUT_ALIASES = {
    'SR': {'SET1': 'S1', 'RESET': 'R'}, 'RS': {'SET': 'S', 'RESET1': 'R1'},
    'CTU': {'RESET': 'R'}, 'CTD': {'LOAD': 'LD'}, 'CTUD': {'RESET': 'R', 'LOAD': 'LD'},
}
# formal names of the inputs of the standard functions that are not IN / IN1, IN2, ...
FUNCTION_INPUTS = {'SEL': ('G', 'IN0', 'IN1'), 'LIMIT': ('MN', 'IN', 'MX')}
for _n in ('SHL', 'SHR', 'ROL', 'ROR'):
    FUNCTION_INPUTS[_n] = ('IN', 'N')
TWO_INPUTS = {'ADD', 'SUB', 'MUL', 'DIV', 'MOD', 'EXPT', 'AND', 'OR', 'XOR', 'GT', 'GE', 'EQ',
              'LE', 'LT', 'NE', 'MAX', 'MIN'}               # at least
STANDARD_FUNCTIONS = TWO_INPUTS | set(FUNCTION_INPUTS) | {
    'MOVE', 'NOT', 'ABS', 'MUX', 'TRUNC', 'SQRT', 'LN', 'LOG', 'EXP', 'SIN', 'COS', 'TAN', 'ASIN',
    'ACOS', 'ATAN', 'LEN', 'LEFT', 'RIGHT', 'MID', 'CONCAT', 'INSERT', 'DELETE', 'REPLACE', 'FIND'}


def std_inputs(block):
    """The names of the inputs of a standard function block, in order; none
    for another name."""
    return [m for m in STD_FB_MEMBERS.get(block, ()) if m not in STD_FB_OUTPUTS]


def ordered_inputs(name, args):
    """The values of the inputs of a call of the standard function ``name``
    in the order of its parameters. Named arguments can be written in any
    order: ``SUB(IN2 := 3, IN1 := 10)`` gives ``[10, 3]``; an input without an
    argument gives None. EN is left out. Arguments with other names, or only
    partly named, keep the order in which they are written."""
    name = name.upper()
    ins = [a for a in args if not a.output and not (a.name and a.name.upper() == 'EN')]
    values = [a.value for a in ins]
    if not ins:
        return values
    least = 2 if name in TWO_INPUTS else 0
    as_written = values + [None] * (least - len(values))
    if any(a.name is None for a in ins):
        return as_written
    names = [a.name.upper() for a in ins]
    formal = FUNCTION_INPUTS.get(name)
    if formal is None:
        first, formal = (0, ['K']) if name == 'MUX' else (1, [])
        numbers = [int(m.group(1)) for m in (re.fullmatch(r'IN(\d{1,3})', n) for n in names) if m]
        if not numbers:
            return as_written
        formal = formal + ['IN%d' % i for i in range(first, max(numbers + [least]) + 1)]
    if len(set(names)) < len(names) or not set(names) <= set(formal):
        return as_written
    given = dict(zip(names, values))
    return [given.get(n) for n in formal]


for _n in COUNTER_FBS:
    if _n not in STD_FB_MEMBERS:
        base = _n.split('_')[0]
        STD_FB_MEMBERS[_n] = dict(STD_FB_MEMBERS[base], CV=_n.split('_')[1], PV=_n.split('_')[1])
        FB_INPUT_ALIASES[_n] = FB_INPUT_ALIASES[base]
