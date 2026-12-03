import asyncio
from dataclasses import replace
from decimal import Decimal

import pytest

from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trading import TradeIntent
from test_managed_execution import FakeGate, Settings


def market_intent(**changes):
    data = dict(is_trading=True, action='open', contract='BTC_USDT', direction='long',
        entry_min=55800, entry_max=56000, price=55900, price_tolerance=100,
        sl=55000, take_profits=(57000,), leverage=100, position_pct=5,
        confidence=.99, order_type='market')
    data.update(changes)
    return TradeIntent(**data)


@pytest.mark.parametrize('last,expected', [(55900,'pending'),(55800,'pending'),(56000,'pending'),
    (55801,'pending'),(55999,'pending'),(55799,'review'),(56001,'review')])
def test_market_reference_entry_tolerance_boundaries(last, expected, tmp_path):
    store=SignalStore(tmp_path/f'{last}.db'); gate=FakeGate()
    gate.ticker={'contract':'BTC_USDT','last':str(last)}
    gate.contract={'name':'BTC_USDT','quanto_multiplier':'1','order_size_min':'1','order_size_max':'100000'}
    executor=ManagedTradeExecutor(Settings(),store,gate)
    try:
        result=asyncio.run(executor.execute('tg:-300:1',market_intent()))
        assert result['status']==expected
        orders=[o for o in gate.orders.values() if o['contract']=='BTC_USDT']
        if expected=='pending':
            assert len(orders)==1 and orders[0]['price']=='0' and orders[0]['tif']=='ioc'
            state=store.managed_trades('demo',-300)[0]
            assert state['requested_size']==8  # floor(1,000,000*5%*100/(55900*1))
        else:
            assert not orders
    finally: store.close()


def test_market_entry_needs_explicit_reference_and_tolerance(tmp_path):
    store=SignalStore(tmp_path/'missing.db'); gate=FakeGate()
    gate.ticker={'contract':'BTC_USDT','last':'55900'}
    gate.contract={'name':'BTC_USDT','quanto_multiplier':'1','order_size_min':'1','order_size_max':'100000'}
    executor=ManagedTradeExecutor(Settings(),store,gate)
    try:
        missing_ref=asyncio.run(executor.execute('tg:-300:2',market_intent(price=None)))
        missing_tol=asyncio.run(executor.execute('tg:-300:3',market_intent(price_tolerance=None)))
        assert missing_ref['status']=='review' and missing_tol['status']=='review'
        assert not [w for w in gate.writes if w[0]=='order']
    finally: store.close()


def test_explicit_message_leverage_and_margin_override_defaults(tmp_path):
    store=SignalStore(tmp_path/'override.db'); gate=FakeGate()
    gate.ticker={'contract':'BTC_USDT','last':'55900'}
    gate.contract={'name':'BTC_USDT','quanto_multiplier':'1','order_size_min':'1','order_size_max':'100000'}
    executor=ManagedTradeExecutor(Settings(),store,gate)
    try:
        intent=market_intent(leverage=20,position_pct=2)
        result=asyncio.run(executor.execute('tg:-300:4',intent))
        assert result['status']=='pending'
        assert ('leverage','BTC_USDT',20) in gate.writes
        assert store.managed_trades('demo',-300)[0]['requested_size']==7
    finally: store.close()
