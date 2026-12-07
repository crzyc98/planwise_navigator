"""Promotion hazard configuration service.

This service reads the shipped promotion hazard defaults from the dbt seed
CSV files. Saved settings live in workspace and scenario configs; each run
writes its own seed copies (see ``planalign_orchestrator.pipeline.seed_writer``).
"""

import csv
import logging
from pathlib import Path
from typing import List, Optional

from ..models.promotion_hazard import (
    PromotionHazardAgeMultiplier,
    PromotionHazardBase,
    PromotionHazardConfig,
    PromotionHazardTenureMultiplier,
)

logger = logging.getLogger(__name__)

# Path to dbt seeds directory (relative to project root)
DBT_SEEDS_DIR = Path(__file__).parent.parent.parent / "dbt" / "seeds"


class PromotionHazardService:
    """Service for promotion hazard configuration management."""

    def __init__(self, dbt_seeds_dir: Optional[Path] = None):
        self.dbt_seeds_dir = dbt_seeds_dir or DBT_SEEDS_DIR

    def read_base_config(self) -> PromotionHazardBase:
        """Read base promotion hazard parameters from CSV."""
        csv_path = self.dbt_seeds_dir / "config_promotion_hazard_base.csv"

        if not csv_path.exists():
            raise FileNotFoundError(
                f"Promotion hazard base config not found: {csv_path}"
            )

        try:
            with open(csv_path, "r", newline="") as f:
                reader = csv.DictReader(f)
                row = next(reader)
                return PromotionHazardBase(
                    base_rate=float(row["base_rate"]),
                    level_dampener_factor=float(row["level_dampener_factor"]),
                )
        except (KeyError, StopIteration) as e:
            raise ValueError(f"Malformed promotion hazard base CSV: {e}")

    def read_age_multipliers(self) -> List[PromotionHazardAgeMultiplier]:
        """Read age band multipliers from CSV."""
        csv_path = self.dbt_seeds_dir / "config_promotion_hazard_age_multipliers.csv"

        if not csv_path.exists():
            raise FileNotFoundError(f"Age multipliers config not found: {csv_path}")

        multipliers = []
        try:
            with open(csv_path, "r", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    multipliers.append(
                        PromotionHazardAgeMultiplier(
                            age_band=row["age_band"],
                            multiplier=float(row["multiplier"]),
                        )
                    )
        except KeyError as e:
            raise ValueError(f"Missing required column in age multipliers CSV: {e}")

        return multipliers

    def read_tenure_multipliers(self) -> List[PromotionHazardTenureMultiplier]:
        """Read tenure band multipliers from CSV."""
        csv_path = self.dbt_seeds_dir / "config_promotion_hazard_tenure_multipliers.csv"

        if not csv_path.exists():
            raise FileNotFoundError(f"Tenure multipliers config not found: {csv_path}")

        multipliers = []
        try:
            with open(csv_path, "r", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    multipliers.append(
                        PromotionHazardTenureMultiplier(
                            tenure_band=row["tenure_band"],
                            multiplier=float(row["multiplier"]),
                        )
                    )
        except KeyError as e:
            raise ValueError(f"Missing required column in tenure multipliers CSV: {e}")

        return multipliers

    def read_all(self) -> PromotionHazardConfig:
        """Read all promotion hazard configuration from CSV seed files."""
        return PromotionHazardConfig(
            base=self.read_base_config(),
            age_multipliers=self.read_age_multipliers(),
            tenure_multipliers=self.read_tenure_multipliers(),
        )
