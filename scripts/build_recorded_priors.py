"""Build daily, strictly historical zone/hour priors for recorded advice.

No outcome/final price, feed future, or passenger profile enters these rates.
Each bundle is usable only for a replay starting AFTER its known_through value.
Missing zone slots contribute zero demand, rather than disappearing from means.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd


def build(data_dir, output):
    data_dir, output = Path(data_dir), Path(output)
    demand = pd.read_csv(data_dir / 'zone_demand.csv', dtype={'zone': str},
                         usecols=['zone', 'slot_start', 'orders', 'avg_passenger_price', 'drivers_in_feed'],
                         parse_dates=['slot_start'])
    orders = pd.read_csv(data_dir / 'orders.csv', dtype={'from_zone': str},
                         usecols=['from_zone', 'created_ts', 'trip_duration_s'], parse_dates=['created_ts'])
    demand['hour'] = demand.slot_start.dt.hour
    demand['closed_at'] = demand.slot_start + pd.Timedelta(minutes=15)
    demand['quoted_revenue'] = demand.orders * demand.avg_passenger_price
    orders['hour'] = orders.created_ts.dt.hour
    first = demand.slot_start.min().normalize()
    last = demand.closed_at.max().normalize()
    output.mkdir(parents=True, exist_ok=True)
    written = []
    for cutoff in pd.date_range(first + pd.Timedelta(days=1), last, freq='D'):
        past = demand[demand.closed_at <= cutoff]
        trips = orders[orders.created_ts < cutoff]
        durations = trips.groupby(['from_zone', 'hour']).trip_duration_s.mean().to_dict()
        fallback_duration = max(60, float(trips.trip_duration_s.mean())) if len(trips) else 600
        grouped = past.groupby(['zone', 'hour'])[['orders', 'drivers_in_feed', 'quoted_revenue']].sum()
        days = (cutoff - first).days
        rates = []
        for (zone, hour), row in grouped.iterrows():
            total_orders = float(row['orders'])
            rates.append({'zone': zone, 'hour': int(hour),
                          'orders_per_hour': round(total_orders / days, 5),
                          'orders_per_driver_hour': round(4 * total_orders / max(days * 4, float(row['drivers_in_feed'])), 5),
                          'mean_price': round(float(row['quoted_revenue']) / max(1, total_orders), 2),
                          'trip_minutes': round(float(durations.get((zone, hour), fallback_duration)) / 60, 3)})
        payload = {'schema_version': 1, 'known_through': str(cutoff), 'source_start': str(first),
                   'source': 'historical_zone_demand_and_known_order_fields', 'observed_days': days,
                   'formula': 'lambda=4*sum(orders)/max(4*days,sum(drivers_in_feed)); trips/hour=lambda/(1+lambda*trip_hours)',
                   'rates': rates}
        path = output / ('before-' + cutoff.strftime('%Y%m%d') + '.json')
        path.write_text(json.dumps(payload, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
        written.append(path)
    return written


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('data/raw/drivee_case_data/data'))
    parser.add_argument('--output', type=Path, default=Path('artifacts/recorded-priors'))
    args = parser.parse_args()
    paths = build(args.data_dir, args.output)
    print(f'{len(paths)} historical prior bundles written to {args.output}')
