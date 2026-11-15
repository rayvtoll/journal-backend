from datetime import datetime, timedelta

from django.core.management.base import BaseCommand
from django.db import models
from django.db.models import QuerySet

from project.apps.core.models import Position, OHLCV, RSILiquidation

"""
Notes about how RSI positions are created:
1. RSI is calculcated using 5 minute candles, if previous 5 minutes rsi does not have a 
value, and the current 5 minute rsi is outside 30-70 range, then rsi_active becomes True
2. If RSI is outside 30-70 range, and previous 5 minutes was not outside, then 
rsi_active becomes True as well
3. If rsi_active is True and rsi is above 70, then we keep track of the high of the 
highest candle + the low of that candle since rsi_active became True, and we keep track 
of the number of candles since rsi_active became True. If there is a nice reaction 
meaning a candle closes below the low of the highest candle, then we signal a posible 
position is coming up, depending on the next candles.
4. We then wait for a candle to close in any direction beyond 0.4% to confirm the 
direction of the position.
5. If RSI is no longer outside 30-70 range, or if we have created a position, then 
rsi_active becomes False
"""


def calculate_rsi(candles: list[OHLCV], period: int = 14) -> float:
    """Calculates the RSI for the given candles."""

    if not len(candles) > period:
        print("something went wrong")
        return 50

    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        change = candles[-i].close - candles[-i - 1].close
        if change > 0:
            gains += change
        else:
            losses -= change
    if losses == 0:
        return 100.0
    rs = gains / losses
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return round(rsi, 2)


class Command(BaseCommand):
    help = "Creates Positions based on the current t-Ray-dingbot algorithm conditions."

    def add_arguments(self, parser):
        parser.add_argument(
            "--from-days-ago",
            type=int,
            default=1,
            help="Number of days ago to start fetching data from",
        )
        parser.add_argument(
            "--to-days-ago",
            type=int,
            default=0,
            help="Number of days ago to stop fetching data",
        )

    def handle(self, *args, **options):
        now = datetime.now().replace(
            minute=(datetime.now().minute // 5) * 5, second=0, microsecond=0
        )
        last_rsi = 50
        rsi_side = None
        rsi_active = False
        liquidation_candle = None
        candle_highest_high = None
        candle_lowest_low = None
        candle_close = None
        nr_of_attempts = 0

        for minutes_back in range(
            options["from_days_ago"] * 24 * 60, options["to_days_ago"] * 24 * 60 - 5, -5
        ):
            local_datetime = now - timedelta(days=1) - timedelta(minutes=minutes_back)

            # get candles for the last 75 minutes, so we can calculate the rsi
            rsi_candles = OHLCV.objects.filter(
                datetime__gte=local_datetime - timedelta(minutes=70),
                datetime__lte=local_datetime,
                timeframe="5m",
                symbol="BTC/USDT:USDT",
            ).order_by("datetime")
            rsi_candles = list(rsi_candles)
            new_rsi = calculate_rsi(rsi_candles)
            if rsi_active:
                if rsi_side == "LONG" and rsi_candles[-1].low < candle_lowest_low:
                    nr_of_attempts = 0
                    liquidation_candle = rsi_candles[-1]
                    candle_lowest_low = rsi_candles[-1].low
                elif rsi_side == "SHORT" and rsi_candles[-1].high > candle_highest_high:
                    nr_of_attempts = 0
                    liquidation_candle = rsi_candles[-1]
                    candle_highest_high = rsi_candles[-1].high
                candle_close = rsi_candles[-1].close
                nr_of_attempts += 1
                if nr_of_attempts > 2:
                    rsi_active = False
                    candle_highest_high = None
                    candle_lowest_low = None
                    candle_close = None
                    liquidation_candle = None
                    continue

                if not liquidation_candle:
                    liquidation_candle = rsi_candles[-1]

                if rsi_side == "LONG" and candle_close > liquidation_candle.high:
                    # TODO: we have reaction and should fire old logic below (maybe
                    # in the form of a function?)
                    rsi_active = False
                    create_rsi_positions(liquidation_candle, rsi_candles[-1], rsi_side)
                    candle_highest_high = None
                    candle_lowest_low = None
                    candle_close = None
                    liquidation_candle = None
                    nr_of_attempts = 0
                    continue

                if rsi_side == "SHORT" and candle_close < liquidation_candle.low:
                    # TODO: we have reaction and should fire old logic below (maybe
                    # in the form of a function?)
                    rsi_active = False
                    create_rsi_positions(liquidation_candle, rsi_candles[-1], rsi_side)
                    candle_highest_high = None
                    candle_lowest_low = None
                    candle_close = None
                    liquidation_candle = None
                    nr_of_attempts = 0
                    continue

                if new_rsi > 30 and new_rsi < 70:
                    rsi_active = False
                    # print(f"RSI is now inactive at {new_rsi} on {local_datetime}")
            if new_rsi <= 30 and last_rsi > 30 and not rsi_active:
                rsi_active = True
                rsi_side = "LONG"
                candle_highest_high = rsi_candles[-1].high
                candle_lowest_low = rsi_candles[-1].low
                candle_close = rsi_candles[-1].close
                liquidation_candle = rsi_candles[-1]
                # print(f"{rsi_side=}, {new_rsi=}, {last_rsi=}, {local_datetime=}")
            elif new_rsi >= 70 and last_rsi < 70 and not rsi_active:
                rsi_active = True
                rsi_side = "SHORT"
                candle_highest_high = rsi_candles[-1].high
                candle_lowest_low = rsi_candles[-1].low
                candle_close = rsi_candles[-1].close
                liquidation_candle = rsi_candles[-1]
                # print(f"{rsi_side=}, {new_rsi=}, {last_rsi=}, {local_datetime=}")

            last_rsi = new_rsi


def create_rsi_positions(
    liquidation_candle: OHLCV, confirmation_candle: OHLCV, side: str
):
    """
    Creates a position based on the liquidation candle and confirmation candle.

    Kwargs:
        liquidation_candle: The candle that caused the liquidation.
        confirmation_candle: The candle that confirmed the direction of the position.
        side: The side of the position (LONG or SHORT).
    """
    ohlcv_candles = OHLCV.objects.filter(
        datetime__gte=confirmation_candle.datetime,
        datetime__lte=confirmation_candle.datetime + timedelta(hours=10),
        symbol="BTC/USDT:USDT",
        timeframe="5m",
    ).order_by("datetime")

    if not ohlcv_candles.exists():
        return

    ohlcv_candles = list(ohlcv_candles)
    candles_after_liquidation = ohlcv_candles[1:]

    if not candles_after_liquidation:
        return

    confirmation_candles = 0
    for i, candle in enumerate(candles_after_liquidation, start=1):
        if side == "LONG" and candle.close > liquidation_candle.high:
            confirmation_candle = candle
            confirmation_candles = i
            break
        elif side == "SHORT" and candle.close < liquidation_candle.low:
            confirmation_candle = candle
            confirmation_candles = i
            break

    if not confirmation_candles:
        return

    candles_after_confirmation = OHLCV.objects.filter(
        datetime__gte=confirmation_candle.datetime,
        datetime__lte=confirmation_candle.datetime + timedelta(days=7),
        symbol="BTC/USDT:USDT",
        timeframe="5m",
    ).order_by("datetime")
    for candles_before_entry, candle in enumerate(candles_after_confirmation, start=1):
        if candle.close > confirmation_candle.close * 1.004:
            if side == "LONG":
                position, created = Position.objects.get_or_create(
                    liquidation_datetime=liquidation_candle.datetime,
                    start=candle.datetime + timedelta(minutes=5),
                    side=Position._PostionSideChoices.LONG,
                    amount=0.0001,
                    symbol="BTCUSDT",
                    strategy_type="rsi_reversed",
                    confirmation_candles=confirmation_candles,
                    candles_before_entry=candles_before_entry,
                    liquidation_amount=0,
                    nr_of_liquidations=confirmation_candles,
                    timeframe="5m",
                )
                position.entry_price = round(candle.close * 0.9999, 1)
                position.save()
                print(created, position)
                break
            break
        if candle.close < confirmation_candle.close * 0.996:
            if side == "SHORT":
                position, created = Position.objects.get_or_create(
                    liquidation_datetime=liquidation_candle.datetime,
                    start=candle.datetime + timedelta(minutes=5),
                    side=Position._PostionSideChoices.SHORT,
                    amount=0.0001,
                    symbol="BTCUSDT",
                    strategy_type="rsi_reversed",
                    confirmation_candles=confirmation_candles,
                    candles_before_entry=candles_before_entry,
                    liquidation_amount=0,
                    nr_of_liquidations=confirmation_candles,
                    timeframe="5m",
                )
                position.entry_price = round(candle.close * 1.0001, 1)
                position.save()
                print(created, position)
                break
            break
