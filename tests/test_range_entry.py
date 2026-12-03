import asyncio

import pytest

from ict_signal.managed_execution import ManagedTradeExecutor
from ict_signal.storage import SignalStore
from ict_signal.trading import TradeIntent
from test_managed_execution import FakeGate, Settings


@pytest.mark.parametrize('mode,expected_prices,expected_sizes', [
    ('first', [1620.0], [61]),
    ('midpoint', [1610.0], [62]),
    ('split_ends', [1620.0, 1600.0], [31, 30]),
])
@pytest.mark.parametrize('ticker', [1500, 1610, 1650])
def test_range_mode_places_selected_limit_orders_without_market_chasing(mode, expected_prices, expected_sizes, ticker, tmp_path):
    store=SignalStore(tmp_path/f'{mode}-{ticker}.db')
    gate=FakeGate(); gate.ticker['last']=str(ticker)
    store.set_runtime_setting('auto_trade_range_mode', mode)
    executor=ManagedTradeExecutor(Settings(),store,gate)
    intent=TradeIntent(True,'open','ETH_USDT',direction='long',entry_min=1600,entry_max=1620,
        sl=1500,take_profits=(1700,),position_pct=1,leverage=10,confidence=.99)
    try:
        result=asyncio.run(executor.execute(f'tg:-200:{ticker}:case',intent))
        assert result['status']=='pending'
        order_ids=[row.get('id') for row in gate.orders.values() if row.get('contract')=='ETH_USDT']
        orders=[gate.orders[order_id] for order_id in order_ids]
        assert [float(order['price']) for order in orders] == expected_prices
        assert [int(order['size']) for order in orders] == expected_sizes
        assert all(order['tif']=='gtc' for order in orders)
        assert all(order['price'] != '0' for order in orders)
    finally: store.close()


@pytest.mark.parametrize('mode,expected_prices,expected_sizes', [
    ('first', [1600.0], [-62]),
    ('midpoint', [1610.0], [-62]),
    ('split_ends', [1600.0, 1620.0], [-31, -31]),
])
def test_short_range_modes_are_direction_symmetric(mode, expected_prices, expected_sizes, tmp_path):
    store=SignalStore(tmp_path/f'short-{mode}.db')
    gate=FakeGate(); gate.ticker['last']='1610'
    store.set_runtime_setting('auto_trade_range_mode', mode)
    executor=ManagedTradeExecutor(Settings(),store,gate)
    intent=TradeIntent(True,'open','ETH_USDT',direction='short',entry_min=1600,entry_max=1620,
        sl=1700,take_profits=(1500,),position_pct=1,leverage=10,confidence=.99)
    try:
        assert asyncio.run(executor.execute(f'tg:-201:{101 if mode == "first" else 102 if mode == "midpoint" else 103}',intent))['status']=='pending'
        order_ids=[row.get('id') for row in gate.orders.values() if row.get('contract')=='ETH_USDT']
        orders=[gate.orders[order_id] for order_id in order_ids]
        assert [float(order['price']) for order in orders] == expected_prices
        assert [int(order['size']) for order in orders] == expected_sizes
        assert all(order['tif']=='gtc' for order in orders)
    finally: store.close()


def test_explicit_market_order_ignores_range_mode(tmp_path):
    store=SignalStore(tmp_path/'market-range.db')
    gate=FakeGate(); gate.ticker['last']='1610'
    store.set_runtime_setting('auto_trade_range_mode','split_ends')
    executor=ManagedTradeExecutor(Settings(),store,gate)
    intent=TradeIntent(True,'open','ETH_USDT',direction='long',entry_min=1600,entry_max=1620,
        sl=1500,take_profits=(1700,),position_pct=1,leverage=10,order_type='market',confidence=.99)
    try:
        assert asyncio.run(executor.execute('tg:-202:1:market',intent))['status']=='pending'
        order_ids=[row.get('id') for row in gate.orders.values() if row.get('contract')=='ETH_USDT']
        orders=[gate.orders[order_id] for order_id in order_ids]
        assert len(orders)==1 and orders[0]['price']=='0' and orders[0]['tif']=='ioc'
    finally: store.close()


def test_split_mode_divides_fixed_size_with_odd_remainder(tmp_path):
    store=SignalStore(tmp_path/'fixed-range.db')
    gate=FakeGate()
    settings=Settings(auto_trade_size_mode='fixed',auto_trade_size=5)
    executor=ManagedTradeExecutor(settings,store,gate)
    store.set_runtime_setting('auto_trade_range_mode','split_ends')
    intent=TradeIntent(True,'open','ETH_USDT',direction='long',entry_min=1600,entry_max=1620,
        sl=1500,take_profits=(1700,),size=None,leverage=10,confidence=.99)
    try:
        assert asyncio.run(executor.execute('tg:-202:2:split',intent))['status']=='pending'
        order_ids=[row.get('id') for row in gate.orders.values() if row.get('contract')=='ETH_USDT']
        orders=[gate.orders[order_id] for order_id in order_ids]
        assert [int(order['size']) for order in orders]==[3,2]
    finally: store.close()


def test_range_without_required_stop_does_not_submit(tmp_path):
    store=SignalStore(tmp_path/'bad-stop.db')
    gate=FakeGate(); executor=ManagedTradeExecutor(Settings(),store,gate)
    intent=TradeIntent(True,'open','ETH_USDT',direction='long',entry_min=1600,entry_max=1620,
        sl=1630,take_profits=(1700,),position_pct=1,leverage=10,confidence=.99)
    try:
        assert asyncio.run(executor.execute('tg:-200:300',intent))['status']=='review'
        assert not gate.writes
    finally: store.close()
