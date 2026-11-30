#!/usr/bin/env python3
"""Run the TransAct escrow (CleanSwapHTLC.sol) on a real EVM.

Uses py-evm through eth-tester (no node, no network) to deploy TestUSDT and
CleanSwapHTLC and exercise the actual bytecode: lock, claim with the right
preimage, claim with a wrong preimage, double claim, refund before and after the
timelock, and the balance movements those imply - plus the `swaps(id)` getter
the app reads over eth_call, encoded here with eth_abi and compared with what
the page's mock endpoint answers with.

Requires: solc (SOLC env var or .tools/solc-*), plus eth-tester, py-evm and eth-abi.
    pip install --target .tools/py eth-tester py-evm eth-abi eth-utils
    PYTHONPATH=.tools/py python3 test/contract-evm.py
"""
import ast
import glob
import json
import os
import re
import subprocess
import sys

from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_tester import EthereumTester, PyEVMBackend
from eth_tester.exceptions import TransactionFailed
from eth_utils import keccak, to_bytes

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD = os.path.join(ROOT, 'build')
SOLC = os.environ.get('SOLC') or (glob.glob(os.path.join(ROOT, '.tools', 'solc-linux-amd64-*')) or [None])[0]

fails = []


def check(name, ok, detail=''):
    print(('PASS ' if ok else 'FAIL ') + name + (('   [' + str(detail) + ']') if detail else ''))
    if not ok:
        fails.append(name)


def compile_contracts():
    if not SOLC or not os.path.exists(SOLC):
        sys.exit('solc not found — set SOLC=/path/to/solc')
    os.makedirs(BUILD, exist_ok=True)
    subprocess.run([SOLC, '--optimize', '--optimize-runs', '200', '--combined-json', 'abi,bin',
                    'contracts/CleanSwapHTLC.sol', 'contracts/TestUSDT.sol',
                    '-o', BUILD, '--overwrite'], cwd=ROOT, check=True, capture_output=True)
    data = json.load(open(os.path.join(BUILD, 'combined.json')))
    out = {}
    for key, art in data['contracts'].items():
        name = key.split(':')[1]
        out[name] = {'abi': art['abi'], 'bin': art['bin']}
    return out


def selector(sig):
    return keccak(text=sig)[:4]


t = EthereumTester(backend=PyEVMBackend())


def now():
    return int(t.get_block_by_number('latest')['timestamp'])


def mine(n):
    a, b = accounts[0], accounts[1]
    for _ in range(n):
        t.send_transaction({'from': a, 'to': b, 'value': 0, 'gas': 21000})


def send(to, sig, types, args, frm, gas=400000):
    data = '0x' + (selector(sig) + abi_encode(types, args)).hex()
    tx = t.send_transaction({'from': frm, 'to': to, 'data': data, 'gas': gas})
    return t.get_transaction_receipt(tx)


def view(to, sig, types, args, out_types):
    data = '0x' + (selector(sig) + abi_encode(types, args)).hex()
    raw = t.call({'from': accounts[0], 'to': to, 'data': data})
    if isinstance(raw, str):
        raw = bytes.fromhex(raw[2:] if raw.startswith('0x') else raw)
    return abi_decode(out_types, bytes(raw))


def revert_reason(to, sig, types, args, frm):
    """eth-tester mines a failed call with status 0 instead of raising, so the
    receipt status is what says whether the EVM reverted."""
    try:
        rc = send(to, sig, types, args, frm)
    except TransactionFailed as e:
        return 'revert: ' + str(e)[:80]
    return 'revert: status 0' if rc.get('status', 1) == 0 else 'no revert'


def revert_data(to, sig, types, args, frm):
    """The revert data a static call returns, read through eth-tester's own
    `call`. eth-tester reports that data as the bytes' repr, so it is decoded
    here: a Panic(uint256) is the 4-byte selector 0x4e487b71 followed by the
    panic code, which is how the tests tell an arithmetic panic from the
    contract's own errors."""
    data = '0x' + (selector(sig) + abi_encode(types, args)).hex()
    try:
        t.call({'from': frm, 'to': to, 'data': data})
    except TransactionFailed as e:
        try:
            raw = ast.literal_eval(str(e))
            return raw if isinstance(raw, bytes) else str(raw).encode('utf-8', 'ignore')
        except (ValueError, SyntaxError):
            return str(e).encode('utf-8', 'ignore')
    return None


PANIC_SELECTOR = b'\x4e\x48\x7b\x71'


def is_panic(raw):
    return raw is not None and raw[:4] == PANIC_SELECTOR


def deploy(art, frm):
    tx = t.send_transaction({'from': frm, 'data': '0x' + art['bin'], 'gas': 4000000})
    return t.get_transaction_receipt(tx)['contract_address']


def event(receipt, sig):
    """Pick our event out of a receipt (the ERC-20 Transfer logs sit alongside)."""
    want = '0x' + keccak(text=sig).hex()
    for log in receipt['logs']:
        if log['topics'] and log['topics'][0].lower() == want:
            return log
    raise AssertionError('event %s not found' % sig)


arts = compile_contracts()
accounts = t.get_accounts()
taker, maker = accounts[1], accounts[2]
concrete = {k: v for k, v in arts.items() if v['bin']}
check('solc: every contract compiled to bytecode', len(concrete) == 6 and 'CleanSwapHTLC' in concrete,
      ', '.join('%s %dB' % (k, len(v['bin']) // 2) for k, v in concrete.items()))

usdt = deploy(arts['TestUSDT'], accounts[0])
htlc = deploy(arts['CleanSwapHTLC'], accounts[0])
check('deploy: TestUSDT + CleanSwapHTLC live on py-evm', bool(usdt) and bool(htlc),
      'usdt=%s htlc=%s' % (str(usdt)[:12], str(htlc)[:12]))

# faucet + approve
send(usdt, 'faucet()', [], [], taker)
cash = 10_000 * 10 ** 6
check('TestUSDT.faucet(): 10,000 USDT minted', view(usdt, 'balanceOf(address)', ['address'], [taker], ['uint256'])[0] == cash)
send(usdt, 'approve(address,uint256)', ['address', 'uint256'], [htlc, cash], taker)
check('TestUSDT.approve(): HTLC allowance set',
      view(usdt, 'allowance(address,address)', ['address', 'address'], [taker, htlc], ['uint256'])[0] == cash)

# ---- lock ------------------------------------------------------------------
R = bytes.fromhex('aa' * 32)
H = keccak(text='unused')[:0] + __import__('hashlib').sha256(R).digest()  # sha256, not keccak
timelock = now() + 1810          # just over MIN_TIMELOCK_DELTA (1800s)
amount = 32_200_000                       # 32.20 USDT (6 decimals)
check('hashlock: derived with sha256 (Bitcoin construction)', len(H) == 32)

too_soon = revert_reason(htlc, 'lock(bytes32,uint256,address,address,uint256)',
                         ['bytes32', 'uint256', 'address', 'address', 'uint256'],
                         [H, now() + 60, maker, usdt, amount], taker)
check('lock: rejects a timelock inside MIN_TIMELOCK_DELTA', 'revert' in too_soon.lower(), too_soon[:60])

# The floor is the app's own: a window that reaches a wallet is never one the
# escrow refuses at the door, and the refund cannot race the claim by less than
# half an hour.
check('lock: MIN_TIMELOCK_DELTA is 30 minutes, the app\'s own floor for a window',
      view(htlc, 'MIN_TIMELOCK_DELTA()', [], [], ['uint256'])[0] == 1800,
      str(view(htlc, 'MIN_TIMELOCK_DELTA()', [], [], ['uint256'])[0]))
just_under = revert_reason(htlc, 'lock(bytes32,uint256,address,address,uint256)',
                           ['bytes32', 'uint256', 'address', 'address', 'uint256'],
                           [H, now() + 1799, maker, usdt, amount], taker)
check('lock: one second under the floor is refused (TimelockTooSoon)',
      'revert' in just_under.lower(), just_under[:60])

too_far = revert_reason(htlc, 'lock(bytes32,uint256,address,address,uint256)',
                        ['bytes32', 'uint256', 'address', 'address', 'uint256'],
                        [H, now() + 8 * 24 * 3600, maker, usdt, amount], taker)
check('lock: rejects a timelock past MAX_TIMELOCK_DELTA (7 days)', 'revert' in too_far.lower(), too_far[:60])
check('lock: MAX_TIMELOCK_DELTA is exposed for the app to mirror',
      view(htlc, 'MAX_TIMELOCK_DELTA()', [], [], ['uint256'])[0] == 7 * 24 * 3600,
      str(view(htlc, 'MAX_TIMELOCK_DELTA()', [], [], ['uint256'])[0]))

lock_rc = send(htlc, 'lock(bytes32,uint256,address,address,uint256)',
               ['bytes32', 'uint256', 'address', 'address', 'uint256'],
               [H, timelock, maker, usdt, amount], taker)
swap_id = to_bytes(hexstr=event(lock_rc, 'Locked(bytes32,address,address,address,uint256,bytes32,uint256)')['topics'][1])
check('lock: escrows USDT in the contract',
      view(usdt, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0] == amount)
check('lock: taker debited', view(usdt, 'balanceOf(address)', ['address'], [taker], ['uint256'])[0] == cash - amount)
stored = view(htlc, 'getSwap(bytes32)', ['bytes32'], [swap_id],
              ['bytes32', 'uint256', 'uint256', 'address', 'address', 'address', 'bool', 'bool'])
check('lock: swap record matches (hashlock, amount, timelock)', stored[0] == H and stored[1] == amount and stored[2] == timelock)
check('lock: swapId equals computeSwapId() - the terms and the funding address',
      view(htlc, 'computeSwapId(bytes32,address,address,address,uint256,uint256)',
           ['bytes32', 'address', 'address', 'address', 'uint256', 'uint256'],
           [H, taker, maker, usdt, amount, timelock], ['bytes32'])[0] == swap_id)
check('lock: the same terms from another address give another id',
      view(htlc, 'computeSwapId(bytes32,address,address,address,uint256,uint256)',
           ['bytes32', 'address', 'address', 'address', 'uint256', 'uint256'],
           [H, accounts[7], maker, usdt, amount, timelock], ['bytes32'])[0] != swap_id)

# ---- the getter the app reads over eth_call --------------------------------
# `swaps(id)` is the app's only source of truth for the USDT leg: eight static
# words in the struct's order, exactly as an eth_call returns them.
def swaps_raw(sid):
    data = '0x' + (selector('swaps(bytes32)') + abi_encode(['bytes32'], [sid])).hex()
    out = t.call({'from': accounts[0], 'to': htlc, 'data': data})
    if isinstance(out, str):
        out = bytes.fromhex(out[2:] if out.startswith('0x') else out)
    return bytes(out), abi_decode(['bytes32', 'uint256', 'uint256', 'address', 'address', 'address', 'bool', 'bool'], bytes(out))

_lock_bytes, _lock_words = swaps_raw(swap_id)
check('swaps(id): the getter returns the whole record',
      len(_lock_bytes) == 8 * 32 and _lock_words[0] == H and _lock_words[1] == amount and _lock_words[2] == timelock,
      '%d bytes, %d USDT units' % (len(_lock_bytes), _lock_words[1]))
check('swaps(id): token, sender, receiver and the one-shot flags',
      _lock_words[3].lower() == usdt.lower() and _lock_words[4].lower() == taker.lower()
      and _lock_words[5].lower() == maker.lower() and _lock_words[6] is False and _lock_words[7] is False)
_unknown, _uwords = swaps_raw(bytes.fromhex('99' * 32))
check('swaps(unknown): eight zero words, which the app reads as "not locked"',
      _unknown == b'\x00' * 256 and _uwords[4] == '0x' + '0' * 40, _unknown.hex()[:16] + '...')

# ---- claim -----------------------------------------------------------------
wrong = revert_reason(htlc, 'claim(bytes32,bytes32)', ['bytes32', 'bytes32'],
                      [swap_id, b'\xbb' * 32], accounts[3])
check('claim: wrong preimage reverts (HashlockMismatch)', 'revert' in wrong.lower(), wrong[:60])

claim_rc = send(htlc, 'claim(bytes32,bytes32)', ['bytes32', 'bytes32'], [swap_id, R], accounts[3])
check('claim: receiver paid', view(usdt, 'balanceOf(address)', ['address'], [maker], ['uint256'])[0] == amount)
check('claim: escrow emptied', view(usdt, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0] == 0)
topic_claim = t.get_transaction_receipt  # keep linters quiet
ev = event(claim_rc, 'Claimed(bytes32,bytes32)')
ev_data = to_bytes(hexstr=ev['data']) if isinstance(ev['data'], str) else bytes(ev['data'])
check('claim: emits Claimed(swapId) with R in the data',
      to_bytes(hexstr=ev['topics'][1]) == swap_id and ev_data[-32:] == R,
      ev_data.hex()[:16] + '…')
check('claim: anyone may submit R (front-run is harmless, funds are fixed)',
      claim_rc['from'].lower() == accounts[3].lower())

again = revert_reason(htlc, 'claim(bytes32,bytes32)', ['bytes32', 'bytes32'], [swap_id, R], accounts[3])
check('claim: second claim reverts (AlreadySettled)', 'revert' in again.lower(), again[:60])

_claimed, _cwords = swaps_raw(swap_id)
check('swaps(id): after the claim the record says claimed and still pays the receiver',
      _cwords[6] is True and _cwords[7] is False and _cwords[5].lower() == maker.lower() and _cwords[1] == amount)

# ---- refund ----------------------------------------------------------------
taker2 = accounts[4]
send(usdt, 'transfer(address,uint256)', ['address', 'uint256'], [taker2, amount], taker)
send(usdt, 'approve(address,uint256)', ['address', 'uint256'], [htlc, amount], taker2)
tl2 = now() + 1805
lock2 = send(htlc, 'lock(bytes32,uint256,address,address,uint256)',
             ['bytes32', 'uint256', 'address', 'address', 'uint256'],
             [H, tl2, maker, usdt, amount], taker2)
swap2 = to_bytes(hexstr=event(lock2, 'Locked(bytes32,address,address,address,uint256,bytes32,uint256)')['topics'][1])

early = revert_reason(htlc, 'refund(bytes32)', ['bytes32'], [swap2], accounts[5])
check('refund: refuses before the timelock (TimelockNotExpired)', 'revert' in early.lower(), early[:60])

mine(max(0, tl2 - now()) + 2)
check('refund: timelock has passed on chain', now() >= tl2, 'now=%d timelock=%d' % (now(), tl2))

claim_late = revert_reason(htlc, 'claim(bytes32,bytes32)', ['bytes32', 'bytes32'], [swap2, R], accounts[3])
check('claim: closed after the timelock (TimelockExpired)', 'revert' in claim_late.lower(), claim_late[:60])

refund_rc = send(htlc, 'refund(bytes32)', ['bytes32'], [swap2], accounts[5])
check('refund: sender made whole', view(usdt, 'balanceOf(address)', ['address'], [taker2], ['uint256'])[0] == amount)
check('refund: emits Refunded(swapId)', to_bytes(hexstr=event(refund_rc, 'Refunded(bytes32)')['topics'][1]) == swap2)

again2 = revert_reason(htlc, 'refund(bytes32)', ['bytes32'], [swap2], accounts[5])
check('refund: second refund reverts (AlreadySettled)', 'revert' in again2.lower(), again2[:60])

# ---- tokens that do not behave ---------------------------------------------
# The escrow refuses a token whose balance movement is not the agreed amount,
# and accepts one that returns nothing, because the balance is what it checks.
fee = deploy(arts['FeeUSDT'], accounts[0])
sender_fee = accounts[6]
send(fee, 'faucet()', [], [], sender_fee)
check('FeeUSDT.faucet(): a fee-on-transfer token is funded',
      view(fee, 'balanceOf(address)', ['address'], [sender_fee], ['uint256'])[0] == 10_000 * 10 ** 6)
send(fee, 'approve(address,uint256)', ['address', 'uint256'], [htlc, amount], sender_fee)
fee_lock = revert_reason(htlc, 'lock(bytes32,uint256,address,address,uint256)',
                         ['bytes32', 'uint256', 'address', 'address', 'uint256'],
                         [H, now() + 3600, maker, fee, amount], sender_fee)
check('lock: a fee-on-transfer token is refused (TransferAmountMismatch)',
      'revert' in fee_lock.lower(), fee_lock[:60])
check('lock: the refused lock left nothing in escrow',
      view(fee, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0] == 0,
      str(view(fee, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0]))

quiet = deploy(arts['QuietUSDT'], accounts[0])
sender_quiet = accounts[7]
send(quiet, 'faucet()', [], [], sender_quiet)
send(quiet, 'approve(address,uint256)', ['address', 'uint256'], [htlc, amount], sender_quiet)
quiet_rc = send(htlc, 'lock(bytes32,uint256,address,address,uint256)',
                ['bytes32', 'uint256', 'address', 'address', 'uint256'],
                [H, now() + 3600, maker, quiet, amount], sender_quiet)
quiet_id = to_bytes(hexstr=event(quiet_rc, 'Locked(bytes32,address,address,address,uint256,bytes32,uint256)')['topics'][1])
check('lock: a token that returns no bool is accepted', view(quiet, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0] == amount)
send(htlc, 'claim(bytes32,bytes32)', ['bytes32', 'bytes32'], [quiet_id, R], accounts[8])
check('claim: the quiet token pays the receiver in full',
      view(quiet, 'balanceOf(address)', ['address'], [maker], ['uint256'])[0] == amount)

# ---- the door --------------------------------------------------------------
# A zero hashlock can never be claimed (sha256 never returns zero), and a
# receiver that is the escrow would have the tokens paid back into the escrow:
# both are refused before any token moves.
zero_hash = revert_reason(htlc, 'lock(bytes32,uint256,address,address,uint256)',
                          ['bytes32', 'uint256', 'address', 'address', 'uint256'],
                          [b'\x00' * 32, now() + 3600, maker, usdt, amount], taker)
check('lock: a zero hashlock is refused (EmptyHashlock)', 'revert' in zero_hash.lower(), zero_hash[:60])
self_pay = revert_reason(htlc, 'lock(bytes32,uint256,address,address,uint256)',
                         ['bytes32', 'uint256', 'address', 'address', 'uint256'],
                         [H, now() + 3600, htlc, usdt, amount], taker)
check('lock: a receiver that is the escrow itself is refused (ReceiverIsEscrow)',
      'revert' in self_pay.lower(), self_pay[:60])

# ---- tokens that are not tokens --------------------------------------------
# The token address is a stranger's word for a contract. An account with no
# code answers no balance and "succeeds" at every call, so the escrow refuses
# it by name before anything is read or moved - and a rebasing token that
# shrinks a balance between the escrow's two reads is refused with its own
# error instead of the subtraction's arithmetic panic.
LOCK_SIG = 'lock(bytes32,uint256,address,address,uint256)'
LOCK_TYPES = ['bytes32', 'uint256', 'address', 'address', 'uint256']

no_code = revert_reason(htlc, LOCK_SIG, LOCK_TYPES,
                        [H, now() + 3600, maker, '0x' + 'ab' * 20, amount], taker)
check('lock: an address with no code is refused as a token (TokenHasNoCode)',
      'revert' in no_code.lower(), no_code[:60])
no_code_data = revert_data(htlc, LOCK_SIG, LOCK_TYPES,
                           [H, now() + 3600, maker, '0x' + 'ab' * 20, amount], taker)
check('lock: the no-code refusal is the contract\'s own error, not a panic',
      no_code_data is not None and not is_panic(no_code_data)
      and no_code_data[:4] == selector('TokenHasNoCode(address)'),
      no_code_data[:8].hex() if no_code_data else 'no revert')

rebase = deploy(arts['RebaseUSDT'], accounts[0])
sender_reb = accounts[7]
send(rebase, 'faucet()', [], [], sender_reb)
# 200 moved in, halved on arrival: the escrow holds exactly 100 units of this
# token before the lock - something a rebase can shrink below its old size.
send(rebase, 'transfer(address,uint256)', ['address', 'uint256'], [htlc, 200], sender_reb)
check('rebase: the escrow holds 100 units of the rebasing token',
      view(rebase, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0] == 100,
      str(view(rebase, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0]))
send(rebase, 'approve(address,uint256)', ['address', 'uint256'], [htlc, 50], sender_reb)
reb_lock = revert_reason(htlc, LOCK_SIG, LOCK_TYPES,
                         [H, now() + 3600, maker, rebase, 50], sender_reb)
check('lock: a rebasing token that shrinks the escrow balance is refused (BalanceShrank)',
      'revert' in reb_lock.lower(), reb_lock[:60])
reb_data = revert_data(htlc, LOCK_SIG, LOCK_TYPES,
                       [H, now() + 3600, maker, rebase, 50], sender_reb)
check('lock: the shrinking-balance refusal is a clean error, not an arithmetic panic',
      reb_data is not None and not is_panic(reb_data)
      and reb_data[:4] == selector('BalanceShrank(address,uint256,uint256)'),
      reb_data[:8].hex() if reb_data else 'no revert')
check('lock: the refused rebasing lock left the escrow\'s old balance whole',
      view(rebase, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0] == 100,
      str(view(rebase, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0]))

# ---- reentrancy -------------------------------------------------------------
# A token is a stranger's contract. This one calls back into the escrow in the
# middle of transferFrom, with a second lock: without the guard one lock would
# become two.
LOCK_SIG = 'lock(bytes32,uint256,address,address,uint256)'
LOCK_TYPES = ['bytes32', 'uint256', 'address', 'address', 'uint256']
re_tok = deploy(arts['ReentrantUSDT'], accounts[0])
sender_re = accounts[9]
cash_re = 10_000 * 10 ** 6
send(re_tok, 'faucet()', [], [], sender_re)
send(re_tok, 'approve(address,uint256)', ['address', 'uint256'], [htlc, 2 * amount], sender_re)
nested = selector(LOCK_SIG) + abi_encode(LOCK_TYPES, [H, now() + 3600, maker, re_tok, amount])
send(re_tok, 'arm(address,bytes)', ['address', 'bytes'], [htlc, nested], accounts[0])
outer_tl = now() + 3700
outer_id = view(htlc, 'computeSwapId(bytes32,address,address,address,uint256,uint256)',
                ['bytes32', 'address', 'address', 'address', 'uint256', 'uint256'],
                [H, sender_re, maker, re_tok, amount, outer_tl], ['bytes32'])[0]
re_lock = revert_reason(htlc, LOCK_SIG, LOCK_TYPES, [H, outer_tl, maker, re_tok, amount], sender_re)
check('guard: a token that re-enters lock mid-transfer is refused', 'revert' in re_lock.lower(), re_lock[:60])
check('guard: the refused lock escrowed nothing',
      view(re_tok, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0] == 0,
      str(view(re_tok, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0]))
check('guard: the sender kept every unit',
      view(re_tok, 'balanceOf(address)', ['address'], [sender_re], ['uint256'])[0] == cash_re)
check('guard: no swap record was left behind under that id', swaps_raw(outer_id)[0] == b'\x00' * 256)

# The same token, armed with a harmless call back, locks normally: what the
# guard refuses is the second entry, not a token that happens to call out.
harmless = selector('computeSwapId(bytes32,address,address,address,uint256,uint256)') + abi_encode(
    ['bytes32', 'address', 'address', 'address', 'uint256', 'uint256'],
    [H, sender_re, maker, re_tok, amount, now() + 3800])
send(re_tok, 'arm(address,bytes)', ['address', 'bytes'], [htlc, harmless], accounts[0])
ctl_rc = send(htlc, LOCK_SIG, LOCK_TYPES, [H, now() + 3800, maker, re_tok, amount], sender_re)
ctl_id = to_bytes(hexstr=event(ctl_rc, 'Locked(bytes32,address,address,address,uint256,bytes32,uint256)')['topics'][1])
check('guard: the same token with a harmless call back locks normally',
      view(re_tok, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0] == amount,
      str(view(re_tok, 'balanceOf(address)', ['address'], [htlc], ['uint256'])[0]))
check('guard: the guard is released after a call finishes',
      view(htlc, 'canClaim(bytes32)', ['bytes32'], [ctl_id], ['bool'])[0] is True)

# ---- ordering: the pull comes before the record -----------------------------
# The same token, armed this time with the escrow's own view of the very swap
# it is funding. Inside transferFrom the record has to be empty - the escrow
# has not been paid yet - and only once the token has arrived is it written.
# That is what keeps a stored swap from ever describing money that has not
# moved, and what a token calling back mid-transfer now finds.
ord_tl = now() + 3900
ord_id = view(htlc, 'computeSwapId(bytes32,address,address,address,uint256,uint256)',
              ['bytes32', 'address', 'address', 'address', 'uint256', 'uint256'],
              [H, sender_re, maker, re_tok, amount, ord_tl], ['bytes32'])[0]
peek = selector('swaps(bytes32)') + abi_encode(['bytes32'], [ord_id])
send(re_tok, 'arm(address,bytes)', ['address', 'bytes'], [htlc, peek], accounts[0])
send(htlc, LOCK_SIG, LOCK_TYPES, [H, ord_tl, maker, re_tok, amount], sender_re)
ord_ok = view(re_tok, 'lastOk()', [], [], ['bool'])[0]
ord_back = view(re_tok, 'lastReturn()', [], [], ['bytes'])[0]
check('lock: the token is pulled in before the swap record is written',
      ord_ok is True and ord_back == b'\x00' * 256,
      'ok=%s, %d bytes seen from inside the transfer' % (ord_ok, len(ord_back or b'')))
check('lock: and the record is there once the money has arrived',
      swaps_raw(ord_id)[1][0] == H,
      'hashlock ' + swaps_raw(ord_id)[1][0].hex()[:12])

# ---- the app's own encoding ------------------------------------------------
# The UI builds lock() calldata in the browser. These two checks tie that
# encoding to this ABI: the selector constants in the app's source have to hash
# to the signature, and the calldata the page emitted has to decode to the swap
# fields. The app is one script built from src/modules/, and the escapes live in
# core.js; every module is searched, so a moved table is still found.
src = ''.join(open(os.path.join(ROOT, 'src', 'modules', f), encoding='utf-8').read()
              for f in sorted(os.listdir(os.path.join(ROOT, 'src', 'modules'))))
m = re.search(r"SEL = \{(.*?)\}", src, re.S)
table = dict(re.findall(r"(\w+): '([0-9a-f]{8})'", m.group(1))) if m else {}
want = {
    'lock': 'lock(bytes32,uint256,address,address,uint256)',
    'claim': 'claim(bytes32,bytes32)',
    'refund': 'refund(bytes32)',
    'swaps': 'swaps(bytes32)',
    'balance': 'balanceOf(address)',
    'approve': 'approve(address,uint256)',
    'allowance': 'allowance(address,address)'
}
check('app: the selector table is in src/modules/', bool(table), ', '.join(sorted(table)))
check('app: every selector the page sends equals keccak of the contract signature',
      bool(table) and all(table.get(k) == selector(v).hex() for k, v in want.items()),
      ', '.join('%s %s/%s' % (k, table.get(k), selector(v).hex()) for k, v in want.items() if table.get(k) != selector(v).hex()) or 'all match')

# The creation bytecode embedded in the page is the one that deploys this source.
committed = os.path.join(ROOT, 'contracts', 'CleanSwapHTLC.bin')
if os.path.exists(committed):
    cbin = open(committed, encoding='ascii').read().strip()
    check('bytecode: contracts/CleanSwapHTLC.bin matches this source',
          cbin == arts['CleanSwapHTLC']['bin'], '%d bytes' % (len(cbin) // 2))

# The mock endpoint the page is tested against encodes `swaps(id)` here, with
# eth_abi, so the layout the app decodes is not one the tests invented.
mock_path = os.path.join(BUILD, 'mock-record.json')
if os.path.exists(mock_path):
    mock = json.load(open(mock_path))
    rec = mock['record']
    packed = abi_encode(['bytes32', 'uint256', 'uint256', 'address', 'address', 'address', 'bool', 'bool'],
                        [to_bytes(hexstr=rec['hashlock']), int(rec['amount']), int(rec['timelock']),
                         rec['token'], rec['sender'], rec['receiver'], bool(rec['claimed']), bool(rec['refunded'])])
    check('mock: the test endpoint answers swaps(id) exactly as eth_abi encodes it',
          mock['hex'].lower() == '0x' + packed.hex(), '%d bytes' % len(packed))
else:
    print('note: build/mock-record.json missing - run test/headless.js first')

dump = os.path.join(BUILD, 'app-calldata.json')
if os.path.exists(dump):
    d = json.load(open(dump))
    data = bytes.fromhex(d['calldata'][2:])
    check('app: emitted calldata starts with lock()', data[:4] == selector('lock(bytes32,uint256,address,address,uint256)'),
          data[:4].hex())
    hashlock, timelock, receiver, token, amount = abi_decode(
        ['bytes32', 'uint256', 'address', 'address', 'uint256'], data[4:])
    check('app: calldata decodes to the swap fields',
          hashlock == to_bytes(hexstr=d['hashlock']) and timelock == int(d['timelock'])
          and receiver.lower() == d['receiver'].lower() and token.lower() == d['token'].lower()
          and amount == int(d['amount']),
          '%d bytes, %d USDT units' % (len(data), amount))
else:
    print('note: build/app-calldata.json missing - run test/headless.js first')

print('\nEVM checks: %d failed' % len(fails))
sys.exit(1 if fails else 0)
