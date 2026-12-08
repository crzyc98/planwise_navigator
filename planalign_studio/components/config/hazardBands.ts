import type { Band, BandConfig, PromotionHazardConfig } from '../../services/api';

/**
 * Promotion hazard multiplier rows are keyed by band label, and the engine
 * joins on that label. These helpers keep the rows on the labels the bands
 * have, so a renamed or replaced band keeps a multiplier.
 */

export type BandType = 'age' | 'tenure';

interface Row { label: string; multiplier: number }

const DEFAULT_MULTIPLIER = 1;

function bandsOf(bands: BandConfig, type: BandType): Band[] {
  const list = type === 'age' ? bands.age_bands : bands.tenure_bands;
  return [...list].sort((a, b) => a.display_order - b.display_order);
}

function rowsOf(hazard: PromotionHazardConfig, type: BandType): Row[] {
  return type === 'age'
    ? hazard.age_multipliers.map(m => ({ label: m.age_band, multiplier: m.multiplier }))
    : hazard.tenure_multipliers.map(m => ({ label: m.tenure_band, multiplier: m.multiplier }));
}

function withRows(hazard: PromotionHazardConfig, type: BandType, rows: Row[]): PromotionHazardConfig {
  return type === 'age'
    ? { ...hazard, age_multipliers: rows.map(r => ({ age_band: r.label, multiplier: r.multiplier })) }
    : { ...hazard, tenure_multipliers: rows.map(r => ({ tenure_band: r.label, multiplier: r.multiplier })) };
}

/** The hazard config after one band's label changes: its row takes the new label. */
export function renameHazardBand(
  hazard: PromotionHazardConfig, type: BandType, bands: Band[], bandId: number, newLabel: string,
): PromotionHazardConfig {
  const index = bands.findIndex(band => band.band_id === bandId);
  if (index < 0) return hazard;
  const oldLabel = bands[index].band_label;
  const current = rowsOf(hazard, type);
  const sharing = bands.filter(band => band.band_label === oldLabel).length;
  // Rows already off the bands' labels cannot be told apart; "Match rows to bands" fixes those.
  if (current.filter(row => row.label === oldLabel).length !== sharing) return hazard;
  // While a label is being typed it can equal another band's; rename only this band's row.
  const nth = bands.slice(0, index).filter(band => band.band_label === oldLabel).length;
  let seen = 0;
  const rows = current.map(row =>
    row.label === oldLabel && seen++ === nth ? { ...row, label: newLabel } : row);
  return withRows(hazard, type, rows);
}

/**
 * The hazard config after a band list is replaced: one row per new band, with
 * the multiplier of the old band that holds the new band's midpoint. The top
 * band has no real upper end, so it takes the old band that holds its start.
 */
export function hazardForReplacedBands(
  hazard: PromotionHazardConfig, type: BandType, previous: Band[], next: Band[],
): PromotionHazardConfig {
  const current = rowsOf(hazard, type);
  const top = Math.max(...next.map(band => band.max_value));
  const oldTop = previous.reduce<Band | undefined>(
    (highest, band) => (!highest || band.max_value > highest.max_value ? band : highest), undefined);
  const rows = [...next].sort((a, b) => a.display_order - b.display_order).map(band => {
    const point = band.max_value === top ? band.min_value : (band.min_value + band.max_value) / 2;
    const source = previous.find(old => old.min_value <= point && point < old.max_value)
      ?? (oldTop && point >= oldTop.max_value ? oldTop : undefined);
    const row = source && current.find(r => r.label === source.band_label);
    return { label: band.band_label, multiplier: row ? row.multiplier : DEFAULT_MULTIPLIER };
  });
  return withRows(hazard, type, rows);
}

/** One message per band without a multiplier row, row without a band, and repeated row. */
export function hazardBandMismatches(hazard: PromotionHazardConfig, bands: BandConfig): string[] {
  return (['age', 'tenure'] as const).flatMap(type => {
    const bandLabels = bandsOf(bands, type).map(band => band.band_label);
    const rowLabels = rowsOf(hazard, type).map(row => row.label);
    return [
      ...bandLabels.filter(label => !rowLabels.includes(label))
        .map(label => `${type} band '${label}' has no promotion multiplier, so nobody in it is promoted`),
      ...rowLabels.filter(label => !bandLabels.includes(label))
        .map(label => `promotion multiplier '${label}' matches no ${type} band`),
      // Two bands sharing a label is not a row problem; matching rows cannot fix it, and the save refuses it.
      ...[...new Set(bandLabels)]
        .filter(label => rowLabels.filter(row => row === label).length > bandLabels.filter(b => b === label).length)
        .map(label => `promotion multiplier '${label}' is listed twice`),
    ];
  });
}

/**
 * One row per band, for a config whose rows were left on old labels. A band
 * keeps the row with its label. Otherwise, when there are as many rows as
 * bands, it takes the row in its position (a rename); failing that it starts at 1.
 */
export function matchHazardToBands(hazard: PromotionHazardConfig, bands: BandConfig): PromotionHazardConfig {
  return (['age', 'tenure'] as const).reduce((result, type) => {
    const list = bandsOf(bands, type);
    const current = rowsOf(hazard, type);
    const labels = list.map(band => band.band_label);
    const rows = list.map((band, index) => {
      const same = current.find(row => row.label === band.band_label);
      const positional = current.length === list.length && !labels.includes(current[index].label)
        ? current[index] : undefined;
      return { label: band.band_label, multiplier: (same ?? positional)?.multiplier ?? DEFAULT_MULTIPLIER };
    });
    return withRows(result, type, rows);
  }, hazard);
}
