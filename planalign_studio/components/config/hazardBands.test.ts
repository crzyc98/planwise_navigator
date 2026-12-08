import { expect, it } from 'vitest';
import type { Band, BandConfig, PromotionHazardConfig } from '../../services/api';
import { hazardBandMismatches, hazardForReplacedBands, matchHazardToBands, renameHazardBand } from './hazardBands';

const band = (id: number, label: string, min: number, max: number): Band =>
  ({ band_id: id, band_label: label, min_value: min, max_value: max, display_order: id });

const AGE = [band(1, '< 25', 0, 25), band(2, '25-34', 25, 35), band(3, '35+', 35, 999)];
const TENURE = [band(1, '< 2', 0, 2), band(2, '2+', 2, 999)];
const BANDS: BandConfig = { age_bands: AGE, tenure_bands: TENURE };

const HAZARD: PromotionHazardConfig = {
  base: { base_rate: 0.1, level_dampener_factor: 0.15 },
  age_multipliers: [
    { age_band: '< 25', multiplier: 1.6 },
    { age_band: '25-34', multiplier: 1.4 },
    { age_band: '35+', multiplier: 0.7 },
  ],
  tenure_multipliers: [
    { tenure_band: '< 2', multiplier: 0.5 },
    { tenure_band: '2+', multiplier: 1.2 },
  ],
};

it('gives a renamed band\'s row the new label and keeps its multiplier', () => {
  const renamed = renameHazardBand(HAZARD, 'age', AGE, 2, 'Early career');
  expect(renamed.age_multipliers).toEqual([
    { age_band: '< 25', multiplier: 1.6 },
    { age_band: 'Early career', multiplier: 1.4 },
    { age_band: '35+', multiplier: 0.7 },
  ]);
  expect(renamed.tenure_multipliers).toEqual(HAZARD.tenure_multipliers);
});

it('keeps each row with its band when a label passes through another band\'s label', () => {
  // Band 3 is typed to equal band 2's label, then on to its final label.
  const midway = renameHazardBand(HAZARD, 'age', AGE, 3, '25-34');
  const bandsMidway = AGE.map(b => (b.band_id === 3 ? { ...b, band_label: '25-34' } : b));
  const done = renameHazardBand(midway, 'age', bandsMidway, 3, '25-34 senior');
  expect(done.age_multipliers).toEqual([
    { age_band: '< 25', multiplier: 1.6 },
    { age_band: '25-34', multiplier: 1.4 },
    { age_band: '25-34 senior', multiplier: 0.7 },
  ]);
});

it('gives replaced bands the multiplier of the old band that holds their midpoint', () => {
  const next = [band(1, '< 30', 0, 30), band(2, '30-49', 30, 50), band(3, '50-59', 50, 60), band(4, '60+', 60, 999)];
  const replaced = hazardForReplacedBands(HAZARD, 'age', AGE, next);
  expect(replaced.age_multipliers).toEqual([
    { age_band: '< 30', multiplier: 1.6 },
    { age_band: '30-49', multiplier: 0.7 },
    { age_band: '50-59', multiplier: 0.7 },
    { age_band: '60+', multiplier: 0.7 },
  ]);
  expect(hazardBandMismatches(replaced, { age_bands: next, tenure_bands: TENURE })).toEqual([]);
});

it('gives a replaced top band the multiplier of the old band that holds its start', () => {
  const next = [band(1, '< 30', 0, 30), band(2, '30+', 30, 999)];
  expect(hazardForReplacedBands(HAZARD, 'age', AGE, next).age_multipliers).toEqual([
    { age_band: '< 30', multiplier: 1.6 },
    { age_band: '30+', multiplier: 1.4 },
  ]);
  // An old top band that ends below the new top band's start still supplies it.
  const capped = [AGE[0], AGE[1], { ...AGE[2], max_value: 100 }];
  const beyond = [band(1, '< 110', 0, 110), band(2, '110+', 110, 999)];
  expect(hazardForReplacedBands(HAZARD, 'age', capped, beyond).age_multipliers[1])
    .toEqual({ age_band: '110+', multiplier: 0.7 });
});

it('leaves rows alone when they were already off the bands\' labels', () => {
  const stale = AGE.map(b => (b.band_id === 2 ? { ...b, band_label: 'Early career' } : b));
  // Band 3 is typed to '25-34', the label a leftover row still carries.
  const midway = renameHazardBand(HAZARD, 'age', stale, 3, '25-34');
  const bandsMidway = stale.map(b => (b.band_id === 3 ? { ...b, band_label: '25-34' } : b));
  const done = renameHazardBand(midway, 'age', bandsMidway, 3, '25-34 plus');
  expect(done).toEqual(midway);
  const finalBands = { ...BANDS, age_bands: bandsMidway.map(b => (b.band_id === 3 ? { ...b, band_label: '25-34 plus' } : b)) };
  expect(matchHazardToBands(done, finalBands).age_multipliers).toEqual([
    { age_band: '< 25', multiplier: 1.6 },
    { age_band: 'Early career', multiplier: 1.4 },
    { age_band: '25-34 plus', multiplier: 0.7 },
  ]);
});

it('reports bands without a row and rows without a band', () => {
  expect(hazardBandMismatches(HAZARD, BANDS)).toEqual([]);
  const renamedBands = { ...BANDS, tenure_bands: [TENURE[0], { ...TENURE[1], band_label: 'Two or more' }] };
  expect(hazardBandMismatches(HAZARD, renamedBands)).toEqual([
    "tenure band 'Two or more' has no promotion multiplier, so nobody in it is promoted",
    "promotion multiplier '2+' matches no tenure band",
  ]);
});

it('reports a repeated row, and matching removes it', () => {
  // A leftover row 'Z' and a band renamed to 'Z' leave two rows on one label.
  const bands: BandConfig = { ...BANDS, tenure_bands: [TENURE[0], { ...TENURE[1], band_label: 'Z' }] };
  const hazard = { ...HAZARD, tenure_multipliers: [HAZARD.tenure_multipliers[0], { tenure_band: 'Z', multiplier: 1.2 }, { tenure_band: 'Z', multiplier: 9 }] };
  expect(hazardBandMismatches(hazard, bands)).toEqual(["promotion multiplier 'Z' is listed twice"]);
  expect(matchHazardToBands(hazard, bands).tenure_multipliers).toEqual([
    { tenure_band: '< 2', multiplier: 0.5 },
    { tenure_band: 'Z', multiplier: 1.2 },
  ]);
});

it('leaves two bands that share a label to the band checks', () => {
  const bands: BandConfig = { ...BANDS, tenure_bands: [{ ...TENURE[0], band_label: 'Z' }, { ...TENURE[1], band_label: 'Z' }] };
  const hazard = { ...HAZARD, tenure_multipliers: [{ tenure_band: 'Z', multiplier: 0.5 }, { tenure_band: 'Z', multiplier: 1.2 }] };
  expect(hazardBandMismatches(hazard, bands)).toEqual([]);
});

it('matches leftover rows to bands by label, then by position, then starts at 1', () => {
  const renamedBands: BandConfig = {
    age_bands: [AGE[0], { ...AGE[1], band_label: 'Early career' }, AGE[2]],
    tenure_bands: [band(1, '< 1', 0, 1), band(2, '1-4', 1, 5), band(3, '5+', 5, 999)],
  };
  const matched = matchHazardToBands(HAZARD, renamedBands);
  expect(matched.age_multipliers).toEqual([
    { age_band: '< 25', multiplier: 1.6 },
    { age_band: 'Early career', multiplier: 1.4 },
    { age_band: '35+', multiplier: 0.7 },
  ]);
  expect(matched.tenure_multipliers).toEqual([
    { tenure_band: '< 1', multiplier: 1 },
    { tenure_band: '1-4', multiplier: 1 },
    { tenure_band: '5+', multiplier: 1 },
  ]);
  expect(hazardBandMismatches(matched, renamedBands)).toEqual([]);
});
