"""Catalogue of the IEC 61131-3 standard function blocks (their outputs are
known without user code; conditions that only activate them are not
suspicious), plus the retentive timer TONR of some vendors."""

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
# names that other editors (CODESYS, IEC 61131-3 2nd edition) give to the same inputs
FB_INPUT_ALIASES = {
    'SR': {'SET1': 'S1', 'RESET': 'R'}, 'RS': {'SET': 'S', 'RESET1': 'R1'},
    'CTU': {'RESET': 'R'}, 'CTD': {'LOAD': 'LD'}, 'CTUD': {'RESET': 'R', 'LOAD': 'LD'},
}
for _n in COUNTER_FBS:
    if _n not in STD_FB_MEMBERS:
        base = _n.split('_')[0]
        STD_FB_MEMBERS[_n] = dict(STD_FB_MEMBERS[base], CV=_n.split('_')[1], PV=_n.split('_')[1])
        FB_INPUT_ALIASES[_n] = FB_INPUT_ALIASES[base]
