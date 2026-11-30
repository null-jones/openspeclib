/**
 * How each selected sensor is told apart on the resampled plot: spectra keep
 * their colour, sensors get a marker symbol (multispectral) and a line dash
 * (all). `glyph` is the same symbol as text, for labels outside Plotly.
 * Styles go by the sensor's position in the selection.
 */
export interface SensorStyle {
  symbol: string;
  dash: string;
  glyph: string;
}

const STYLES: SensorStyle[] = [
  { symbol: 'diamond', dash: 'solid', glyph: '◆' },
  { symbol: 'circle', dash: 'dash', glyph: '●' },
  { symbol: 'square', dash: 'dot', glyph: '■' },
  { symbol: 'triangle-up', dash: 'dashdot', glyph: '▲' },
  { symbol: 'star', dash: 'longdash', glyph: '★' },
  { symbol: 'triangle-down', dash: 'longdashdot', glyph: '▼' },
  { symbol: 'cross', dash: '5px,2px,1px,2px', glyph: '✚' },
  { symbol: 'x', dash: '1px,3px', glyph: '✖' },
];

export function sensorStyle(index: number): SensorStyle {
  return STYLES[index % STYLES.length];
}
