"""Published opening conditions and total-return marks for both capital paths."""
from decimal import Decimal
from functools import cached_property

from a_share_research import capital_simulation, market, screening
from a_share_research.core import stock_codes
from a_share_research.core.market_data import positive_finite


def _symbol(code):
    return stock_codes.to_tushare_security_code(code)


def _number(frame, symbol, field, day):
    if symbol not in frame.index or not positive_finite(value := frame.at[symbol, field]):
        raise market.ScreenError(f'{day} {symbol} {field} 未发布或无效')
    return Decimal(str(value))


class Session:
    def __init__(self, pro, day: str):
        self.pro, self.day = pro, day.replace('-', '')

    def _table(self, api, fields, **params):
        return market.full_table(self.pro, api, trade_date=self.day, fields=fields, **params)

    @cached_property
    def stocks(self):
        return self._table('daily', 'ts_code,open,high,low,close')

    @cached_property
    def fund_bars(self):
        return self._table('fund_daily', 'ts_code,open,high,low,close', ts_code=_symbol(capital_simulation.BENCHMARK))

    @cached_property
    def limits(self):
        return self._table('stk_limit', 'ts_code,up_limit,down_limit')

    @cached_property
    def fund_limits(self):
        return self._table('etf_limit', 'ts_code,up_limit,down_limit', ts_code=_symbol(capital_simulation.BENCHMARK))

    @cached_property
    def factors(self):
        return self._table('adj_factor', 'ts_code,adj_factor')

    @cached_property
    def fund_factors(self):
        return self._table('fund_adj', 'ts_code,adj_factor', ts_code=_symbol(capital_simulation.BENCHMARK))

    @cached_property
    def suspensions(self):
        return market.retrying_query(self.pro, 'suspend_d', trade_date=self.day, suspend_type='S')

    @cached_property
    def limit_down_count(self):
        # A full-day halt has no daily bar. An unpublished limit cannot establish a clear P3 gate.
        floors = self.limits['down_limit'].reindex(self.stocks.index)
        closes = self.stocks['close']
        count = int((closes.gt(0) & closes.le(floors)).sum())
        if count > 500 or (not closes.empty and closes.gt(0).all() and floors.notna().all()):
            return count
        return None

    def factor(self, code):
        factors = self.fund_factors if code == capital_simulation.BENCHMARK else self.factors
        return _number(factors, _symbol(code), 'adj_factor', self.day)

    def quotes(self, codes, previous_factors):
        result = {}
        symbols = {code: _symbol(code) for code in codes}
        opening_halts, full_day = screening.opening_halts(self.suspensions, symbols.values(), self.day)
        for code, symbol in symbols.items():
            bars = self.fund_bars if code == capital_simulation.BENCHMARK else self.stocks
            if symbol not in bars.index and symbol in full_day:
                result[code] = capital_simulation.Quote(None, None, None, None, None, None, False)
                continue
            close = _number(bars, symbol, 'close', self.day)
            opening = None if symbol in opening_halts else _number(bars, symbol, 'open', self.day)
            adj = self.factor(code)
            limits = self.fund_limits if code == capital_simulation.BENCHMARK else self.limits
            up = _number(limits, symbol, 'up_limit', self.day)
            down = _number(limits, symbol, 'down_limit', self.day)
            high = _number(bars, symbol, 'high', self.day)
            # A previously unheld candidate enters at today's factor.
            previous = Decimal(previous_factors[code]) if code in previous_factors else adj
            result[code] = capital_simulation.Quote(opening, close, adj, up, down, previous, high <= down,
                                                  high, _number(bars, symbol, 'low', self.day))
        return result
