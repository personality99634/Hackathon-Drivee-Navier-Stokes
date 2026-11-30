from __future__ import annotations

import numpy as np
import pandas as pd
import torch
from torch import nn

from .data import HORIZONS, SLOT
from .observations import CONTEXT_NAMES

CALENDAR_SIZE = 6
INPUT_SIZE = CALENDAR_SIZE + len(CONTEXT_NAMES)


def calendar_features(start: pd.Timestamp) -> np.ndarray:
    slots = pd.date_range(start, periods=HORIZONS, freq=SLOT)
    minutes = slots.hour.to_numpy() * 60 + slots.minute.to_numpy()
    day = slots.dayofweek.to_numpy()
    return np.stack(
        [
            np.sin(2 * np.pi * minutes / 1440),
            np.cos(2 * np.pi * minutes / 1440),
            np.sin(2 * np.pi * day / 7),
            np.cos(2 * np.pi * day / 7),
            (day >= 5).astype(float),
            np.arange(HORIZONS) / HORIZONS,
        ],
        axis=-1,
    ).astype(np.float32)


def inputs(start: pd.Timestamp, context: np.ndarray) -> np.ndarray:
    result = np.zeros((len(context), HORIZONS, INPUT_SIZE), dtype=np.float32)
    result[:, :, :CALENDAR_SIZE] = calendar_features(start)
    result[:, :, CALENDAR_SIZE:] = context[:, None, :]
    return result


class DemandNetwork(nn.Module):
    """Global MLP: a zone embedding, future calendar and one driver's observations."""

    def __init__(self, zones: int, hidden: int = 64):
        super().__init__()
        self.embedding = nn.Embedding(zones, 12)
        self.network = nn.Sequential(
            nn.Linear(INPUT_SIZE + 12, hidden),
            nn.SiLU(),
            nn.Dropout(0.1),
            nn.Linear(hidden, hidden),
            nn.SiLU(),
            nn.Linear(hidden, 1),
            nn.Softplus(),
        )

    def forward(self, x: torch.Tensor, zone: torch.Tensor) -> torch.Tensor:
        if self.training:
            # Train the SAME predictor to work when local observations are absent.
            keep = (torch.rand((len(x), 1, 1), device=x.device) >= 0.35).to(x.dtype)
            x = torch.cat(
                (x[:, :, :CALENDAR_SIZE], x[:, :, CALENDAR_SIZE:] * keep), dim=-1
            )
        embedding = self.embedding(zone)[:, None, :].expand(-1, HORIZONS, -1)
        return self.network(torch.cat((x, embedding), dim=-1)).squeeze(-1) + 1e-6
