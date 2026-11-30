import numpy as np
import pandas as pd
import pytest

from driver_demand.data import DataError, load_demand
from driver_demand.observations import Observations
from driver_demand.predictor import parse_query
from driver_demand.training import examples, split_ranges


def view(extra=False):
    data = {
        "orders": [
            {"order_id": "7", "created_ts": "2026-10-01 10:00:00", "from_zone": "1"}
        ],
        "feed_snapshots": [
            dict(
                driver_id="1",
                ts="2026-10-01 10:01:00",
                driver_zone="1",
                radius_m="2000",
                order_ids="7",
            ),
            dict(
                driver_id="1",
                ts="2026-10-01 10:03:00",
                driver_zone="1",
                radius_m="2000",
                order_ids="7;7",
            ),
            dict(
                driver_id="2",
                ts="2026-10-01 10:04:00",
                driver_zone="2",
                radius_m="9000",
                order_ids="7",
            ),
        ],
        "smart_notifications": [
            dict(
                driver_id="1",
                sent_ts="2026-10-01 10:02:00",
                order_id="7",
                driver_zone="1",
                status="accept",
            ),
            dict(
                driver_id="1",
                sent_ts="2026-10-01 10:05:00",
                order_id="7",
                driver_zone="1",
                status="forward",
            ),
        ],
    }
    if extra:
        data["orders"].append(
            dict(order_id="8", created_ts="2026-10-01 11:00:00", from_zone="1")
        )
        data["feed_snapshots"].append(
            dict(
                driver_id="1",
                ts="2026-10-01 11:01:00",
                driver_zone="2",
                radius_m="10000",
                order_ids="7;8",
            )
        )
    return data


def test_deduplicate_orders_across_repeated_feed_and_notifications():
    observed = Observations.from_records(view())
    features = observed.features("1", "2026-10-01 10:15:00", ["1", "2"], {})
    np.testing.assert_allclose(np.expm1(features[0, :4]), [1, 1, 1, 1], atol=1e-6)
    assert features[1, 0] == 0
    assert features[0, 10] == 1
    assert features[1, 10] == 0  # driver 2 is not pooled into driver 1's location


def test_future_rows_cannot_change_features():
    before, after = [
        Observations.from_records(view(extra)).features(
            "1", "2026-10-01 10:15:00", ["1", "2"], {}
        )
        for extra in (False, True)
    ]
    np.testing.assert_array_equal(before, after)


def test_cutoff_is_exclusive_and_stale_views_expire():
    observed = Observations.from_records(view())
    assert not observed.features("1", "2026-10-01 10:01:00", ["1"], {}).any()
    assert not observed.features("1", "2026-10-01 12:00:00", ["1"], {}).any()


def test_order_metadata_alone_does_not_make_an_order_visible():
    observed = Observations.from_records({"orders": view()["orders"]})
    assert not observed.features("1", "2026-10-01 10:15:00", ["1"], {}).any()


def test_rolling_payload_matches_full_archive():
    complete = view()
    complete["orders"][0]["created_ts"] = "2026-10-01 08:00:00"
    complete["feed_snapshots"].insert(
        0,
        dict(
            driver_id="1",
            ts="2026-10-01 08:01:00",
            driver_zone="1",
            radius_m="2000",
            order_ids="7",
        ),
    )
    rolling = view()
    rolling["orders"][0]["created_ts"] = "2026-10-01 08:00:00"
    a, b = [
        Observations.from_records(records).features(
            "1", "2026-10-01 10:15:00", ["1"], {}
        )
        for records in (complete, rolling)
    ]
    np.testing.assert_array_equal(a, b)


def test_empty_observed_feed_is_different_from_no_observations():
    data = view()
    data["smart_notifications"] = []
    data["feed_snapshots"] = [
        dict(
            driver_id="1",
            ts="2026-10-01 10:03:00",
            driver_zone="1",
            radius_m="2000",
            order_ids="",
        )
    ]
    features = Observations.from_records(data).features(
        "1", "2026-10-01 10:15:00", ["1"], {}
    )
    assert features[0, 4] == 0
    assert features[0, 11] == 1
    assert features[0, 13] == 1


def test_unknown_metadata_is_not_counted_as_known_zone():
    data = view()
    data["orders"] = []
    observed = Observations.from_records(data)
    assert observed.unresolved_order_ids > 0
    assert observed.features("1", "2026-10-01 10:15:00", ["1"], {})[0, :5].sum() == 0


def test_target_gaps_are_not_zero_filled_and_do_not_create_windows(tmp_path):
    pd.DataFrame(
        {
            "zone": [1, 1, 1, 1, 1],
            "slot_start": [
                "2026-10-01 00:00:00",
                "2026-10-01 00:30:00",
                "2026-10-01 00:45:00",
                "2026-10-01 01:00:00",
                "2026-10-01 01:15:00",
            ],
            "orders": [0, 2, 3, 4, 5],
        }
    ).to_csv(tmp_path / "zone_demand.csv", index=False)
    panel = load_demand(tmp_path)
    assert panel.counts[0, 0] == 0
    assert np.isnan(panel.counts[1, 0])
    batch = examples(panel, Observations.empty(), {}, 0, len(panel.slots))
    assert batch["origins"].tolist() == [2]
    assert batch["y"].tolist() == [[2, 3, 4, 5]]


@pytest.mark.parametrize("counts", [[-1], [1.5], [float("inf")], [""]])
def test_invalid_counts_are_rejected(tmp_path, counts):
    pd.DataFrame(
        dict(zone=[1], slot_start=["2026-10-01 00:00:00"], orders=counts)
    ).to_csv(tmp_path / "zone_demand.csv", index=False)
    with pytest.raises(DataError):
        load_demand(tmp_path)


def test_conflicting_duplicate_targets_rejected(tmp_path):
    pd.DataFrame(
        dict(zone=[1, 1], slot_start=["2026-10-01 00:00:00"] * 2, orders=[1, 2])
    ).to_csv(tmp_path / "zone_demand.csv", index=False)
    with pytest.raises(DataError, match="Конфликт"):
        load_demand(tmp_path)


def test_split_has_no_overlapping_target_intervals():
    ranges = split_ranges(1000)
    sets = []
    for start, end in ranges.values():
        targets = {t + h for t in range(start, end - 3) for h in range(4)}
        assert max(targets) == end - 1
        sets.append(targets)
    assert not sets[0] & sets[1]
    assert not sets[1] & sets[2]


@pytest.mark.parametrize(
    "text, minutes",
    [
        ("Где спрос на 15 минут?", 15),
        ("Спрос на полчаса", 30),
        ("Прогноз заказов на 45 минут", 45),
        ("Спрос на час", 60),
    ],
)
def test_text_horizon(text, minutes):
    assert parse_query(text) == minutes


@pytest.mark.parametrize(
    "text",
    [
        "Спрос на 90 минут",
        "Спрос на 2 часа",
        "Спрос на 1 час 30 минут",
        "Привет",
        "Спрос на два часа",
        "Спрос на 10 секунд",
        "Спрос на завтра",
        "Спрос на 1.5 часа",
    ],
)
def test_unsupported_queries_are_explicit(text):
    with pytest.raises(DataError):
        parse_query(text)
