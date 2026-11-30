import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
// The basic bundle carries only the cartesian trace types (scatter and bar are
// all we use) at roughly a third of the size of the full plotly dist.
import Plotly from 'plotly.js-basic-dist-min';
import createPlotlyComponent from 'react-plotly.js/factory';
import { useAppContext } from '../../state/AppContext';
import { isMissingValue, toMicrometersWithValues } from '../../lib/wavelength-utils';
import type { SpectrumFull } from '../../lib/data/types';
import type { DownsampledResult } from '../../lib/downsampling';
import type { Data, Layout, LegendClickEvent, PlotData, PlotlyHTMLElement, Shape } from 'plotly.js';
import type { SensorDefinition } from '../../types/sensors';
import { HYPERSPECTRAL_BAND_THRESHOLD } from '../../constants/sources';
import { sensorStyle } from '../../constants/sensor-styles';
import { vocabLabel } from '../../format/vocab';

// eslint-disable-next-line @typescript-eslint/no-explicit-any
const factory = (createPlotlyComponent as any).default ?? createPlotlyComponent;
const Plot = factory(Plotly);

const COLORS = [
  '#4f46e5', '#059669', '#dc2626', '#d97706', '#7c3aed',
  '#0891b2', '#e11d48', '#65a30d', '#6366f1', '#ea580c',
  '#2563eb', '#16a34a', '#9333ea', '#ca8a04', '#0d9488',
];

const SHARED_LAYOUT = {
  plot_bgcolor: 'white',
  paper_bgcolor: 'white',
  font: { family: 'Inter, system-ui, sans-serif' },
  hovermode: 'closest' as const,
};

const AXIS = {
  showgrid: true,
  gridcolor: '#f3f4f6',
  zeroline: false,
};

const LEGEND = {
  orientation: 'h' as const,
  yanchor: 'bottom' as const,
  y: 1.01,
  xanchor: 'left' as const,
  x: 0,
  font: { size: 10 },
};

const PLOTLY_CONFIG = {
  responsive: true,
  // Only while the pointer is over the plot: a permanent mode bar sat on top
  // of the legend on narrower charts.
  displayModeBar: 'hover' as const,
  modeBarButtonsToRemove: ['lasso2d' as const, 'select2d' as const],
  displaylogo: false,
};

const MARGIN = { l: 55, r: 15, t: 10, b: 45 };

/** One row of the band strip under the resampled plot, in px. */
const BAND_ROW_PX = 20;
/** Space between the resampled plot and the band strip, in px. */
const BAND_GAP_PX = 18;

/** Window height, kept current on resize. */
function useViewportHeight(): number {
  const [h, setH] = useState(() => window.innerHeight);
  useEffect(() => {
    const onResize = () => setH(window.innerHeight);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);
  return h;
}

function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const mq = window.matchMedia(query);
    const onChange = () => setMatches(mq.matches);
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, [query]);
  return matches;
}

/**
 * Plot height from the window height, so the library and the first rows of
 * results stay in view on a 1080p (or 768p) screen while tall screens get
 * bigger charts.
 */
function plotHeightFor(viewportHeight: number): number {
  return Math.round(Math.min(440, Math.max(240, viewportHeight * 0.36)));
}

/** Height of the band strip (all its rows plus the gap above it), in px. */
function bandStripPx(sensorCount: number): number {
  return sensorCount > 0 ? sensorCount * BAND_ROW_PX + BAND_GAP_PX : 0;
}

/**
 * Y-axis label for the current selection. Overlaying different quantities
 * on one axis is scientifically dubious — when it happens the label says so
 * rather than mislabelling everything "Reflectance".
 */
function yAxisLabel(spectra: SpectrumFull[]): string {
  const quantities = [...new Set(spectra.map((s) => s.quantity))];
  if (quantities.length === 1) {
    const t = quantities[0];
    return t.charAt(0).toUpperCase() + t.slice(1);
  }
  return `Value (mixed: ${quantities.join(', ')})`;
}

/** A warning when plotted spectra mix geometries or quantities. */
function ComparabilityNotice({ spectra }: { spectra: SpectrumFull[] }) {
  const { dispatch } = useAppContext();
  const quantities = [...new Set(spectra.map((s) => s.quantity))];
  const geometries = [...new Set(spectra.map((s) => s.geometry))];
  const known = geometries.filter((g) => g !== 'unknown');
  const explain = (
    <button
      onClick={() => dispatch({ type: 'SET_VIEW', view: 'format', page: 'reference', section: 'geometry' })}
      className="underline hover:text-amber-950"
    >
      Why geometry matters
    </button>
  );
  const notes: ReactNode[] = [];
  if (quantities.length > 1) {
    notes.push(
      <span key="q">
        These spectra measure different quantities ({quantities.join(', ')}); their values are not on the same scale.
      </span>,
    );
  }
  const unknownNote = geometries.includes('unknown') ? ' Some do not state their geometry at all.' : '';
  if (known.length > 1) {
    const sphere = known.includes('directional_hemispherical');
    const probe = known.some((g) => g === 'biconical' || g === 'hemispherical_conical' || g === 'hemispherical_directional');
    notes.push(
      <span key="g">
        These spectra were measured with different geometries ({known.map(vocabLabel).join(', ')}), so their values are
        not directly comparable.
        {sphere && probe && ' An integrating sphere collects light reflected in every direction; a probe or fore-optic sees a small cone, relative to a reference panel.'}
        {unknownNote} {explain}
      </span>,
    );
  } else if (known.length === 1 && geometries.includes('unknown')) {
    notes.push(
      <span key="u">
        Some spectra are {vocabLabel(known[0])}, others do not state their geometry; compare them with care. {explain}
      </span>,
    );
  }
  if (notes.length === 0) return null;
  return (
    <div className="mx-4 mt-1.5 px-2.5 py-1.5 rounded-md bg-amber-50 border border-amber-200 text-[11px] leading-snug text-amber-900 space-y-1" role="note">
      {notes.map((n, i) => (
        <p key={i}>{n}</p>
      ))}
    </div>
  );
}

/**
 * Legend names, deduplicated: identical material names (three "Quartz"
 * samples) get the sample name appended so traces are tellable apart.
 */
function legendNames(spectra: SpectrumFull[]): string[] {
  const counts = new Map<string, number>();
  for (const s of spectra) {
    counts.set(s.material_name, (counts.get(s.material_name) ?? 0) + 1);
  }
  return spectra.map((s) => {
    if ((counts.get(s.material_name) ?? 0) <= 1) return s.material_name;
    const suffix = s.name.length > 42 ? `${s.name.slice(0, 39)}…` : s.name;
    return `${s.material_name} — ${suffix}`;
  });
}

function isHyperspectral(sensor: SensorDefinition): boolean {
  return sensor.bands.length > HYPERSPECTRAL_BAND_THRESHOLD;
}

/** Row label of a sensor in the band strip: its trace symbol and name. */
function stripLabel(sensor: SensorDefinition, index: number): string {
  return `${sensorStyle(index).glyph} ${sensor.name}`;
}

/** What a resampled-plot trace stands for, for the custom legend toggling. */
type TraceRole =
  | { kind: 'data'; spectrumId: string; sensorId: string }
  | { kind: 'legend-spectrum'; spectrumId: string }
  | { kind: 'bands' };

interface ResampledFigure {
  traces: Data[];
  roles: TraceRole[];
}

/**
 * Traces for the resampled plot. Colour is the spectrum, symbol and dash the
 * sensor; the real traces stay out of the legend, which instead lists each
 * spectrum once. Sensors are shown and hidden from the chips under the plot
 * (as legend entries they took rows the plot needs on small screens). A bar
 * trace per sensor draws its bands as centre ± FWHM/2 on the strip below.
 */
function buildResampledFigure(
  spectra: SpectrumFull[],
  names: string[],
  sensors: SensorDefinition[],
  data: Map<string, Map<string, DownsampledResult[]>>,
): ResampledFigure {
  const traces: Data[] = [];
  const roles: TraceRole[] = [];
  const several = sensors.length > 1;

  sensors.forEach((sensor, si) => {
    const style = sensorStyle(si);
    const hyper = isHyperspectral(sensor);
    const bySpectrum = data.get(sensor.id);
    spectra.forEach((spectrum, idx) => {
      const color = COLORS[idx % COLORS.length];
      const ds = bySpectrum?.get(spectrum.id);
      if (!ds) return;
      const validBands = ds
        .filter((b) => b.value !== null)
        .sort((a, b) => a.centerWavelength - b.centerWavelength);
      if (validBands.length === 0) return;
      traces.push({
        x: validBands.map((b) => b.centerWavelength),
        y: validBands.map((b) => b.value!),
        type: 'scatter',
        mode: hyper ? 'lines' : 'lines+markers',
        name: names[idx],
        showlegend: false,
        line: { color, width: hyper ? 1.5 : 2, dash: several ? style.dash : 'solid' },
        marker: hyper
          ? undefined
          : { color, size: 6, symbol: style.symbol, line: { color: 'white', width: 1 } },
        hovertemplate: `${sensor.name} %{text}<br>%{x:.4f} μm<br>%{y:.4f}<extra>%{fullData.name}</extra>`,
        text: validBands.map((b) => b.bandName),
      } as Partial<PlotData>);
      roles.push({ kind: 'data', spectrumId: spectrum.id, sensorId: sensor.id });
    });
  });

  // Legend: one entry per spectrum (its colour).
  spectra.forEach((spectrum, idx) => {
    const color = COLORS[idx % COLORS.length];
    traces.push({
      x: [null],
      y: [null],
      type: 'scatter',
      mode: 'lines',
      name: names[idx],
      line: { color, width: 2 },
      hoverinfo: 'skip',
    } as Partial<PlotData>);
    roles.push({ kind: 'legend-spectrum', spectrumId: spectrum.id });
  });

  // Band strip: every band as a bar from centre − FWHM/2 to centre + FWHM/2.
  sensors.forEach((sensor, si) => {
    const label = stripLabel(sensor, si);
    traces.push({
      type: 'bar',
      orientation: 'h',
      xaxis: 'x2',
      yaxis: 'y2',
      y: sensor.bands.map(() => label),
      x: sensor.bands.map((b) => b.fwhm),
      base: sensor.bands.map((b) => b.centerWavelength - b.fwhm / 2),
      width: 0.72,
      marker: { color: 'rgba(99, 102, 241, 0.28)', line: { color: 'rgba(79, 70, 229, 0.75)', width: 0.75 } },
      customdata: sensor.bands.map((b) => [b.name, b.centerWavelength * 1000, b.fwhm * 1000]),
      hovertemplate:
        '<b>%{customdata[0]}</b><br>centre %{customdata[1]:.1f} nm<br>FWHM %{customdata[2]:.1f} nm' +
        `<extra>${sensor.name}</extra>`,
      showlegend: false,
    } as unknown as Data);
    roles.push({ kind: 'bands' });
  });

  return { traces, roles };
}

function ResampledPlot({
  sensors,
  figure,
  yLabel,
  plotHeight,
  hiddenSensors,
}: {
  sensors: SensorDefinition[];
  figure: ResampledFigure;
  yLabel: string;
  plotHeight: number;
  /** Sensor ids whose traces are hidden (toggled from the chips below). */
  hiddenSensors: Set<string>;
}) {
  const ref = useRef<HTMLDivElement>(null);
  // Spectra hidden from the legend; kept across re-plots.
  const hiddenSpectra = useRef(new Set<string>());
  const hiddenSensorsRef = useRef(hiddenSensors);
  // Set by the plot effect once Plotly has drawn; re-applies trace visibility.
  const applyRef = useRef<(() => void) | null>(null);
  const stripPx = bandStripPx(sensors.length);
  const height = plotHeight + stripPx;

  useEffect(() => {
    if (!ref.current) return;
    const xMin = Math.min(...sensors.map((s) => s.wavelengthMin)) - 0.02;
    const xMax = Math.max(...sensors.map((s) => s.wavelengthMax)) + 0.02;
    // Domains as fractions of the plot area (height minus top/bottom margins).
    const area = height - MARGIN.t - MARGIN.b;
    const stripFrac = (sensors.length * BAND_ROW_PX) / area;
    const gapFrac = BAND_GAP_PX / area;
    const labels = sensors.map(stripLabel);
    const layout: Partial<Layout> = {
      ...SHARED_LAYOUT,
      autosize: true,
      height,
      margin: MARGIN,
      barmode: 'overlay',
      xaxis: {
        ...AXIS,
        range: [xMin, xMax],
        anchor: 'y',
        showticklabels: false,
        ticks: '',
      },
      // The strip's axis follows the plot's on zoom and pan.
      xaxis2: {
        ...AXIS,
        matches: 'x',
        anchor: 'y2',
        title: { text: 'Wavelength (μm)', font: { size: 11 } },
      },
      yaxis: {
        ...AXIS,
        domain: [Math.min(0.9, stripFrac + gapFrac), 1],
        title: { text: yLabel, font: { size: 11 } },
        rangemode: 'tozero',
      },
      yaxis2: {
        domain: [0, Math.min(0.85, stripFrac)],
        type: 'category',
        categoryorder: 'array',
        categoryarray: labels,
        autorange: 'reversed',
        fixedrange: true,
        showgrid: false,
        zeroline: false,
        tickfont: { size: 10, color: '#4b5563' },
        automargin: true,
      },
      legend: LEGEND,
    };
    // Deep-clone traces so Plotly's internal mutation doesn't break React state.
    const cloned = JSON.parse(JSON.stringify(figure.traces));
    const el = ref.current;
    // A spectrum's legend entry hides it for every sensor; a sensor's chip
    // hides that sensor for every spectrum.
    const spectraOff = hiddenSpectra.current;
    const applyVisibility = () => {
      const sensorsOff = hiddenSensorsRef.current;
      const visible = figure.roles.map((r): boolean | 'legendonly' => {
        if (r.kind === 'data') return !spectraOff.has(r.spectrumId) && !sensorsOff.has(r.sensorId);
        if (r.kind === 'legend-spectrum') return spectraOff.has(r.spectrumId) ? 'legendonly' : true;
        return true; // band rows stay, so a hidden sensor's bands are still shown
      });
      void Plotly.restyle(el, { visible } as unknown as Partial<PlotData>);
    };
    let alive = true;
    void Plotly.newPlot(el, cloned, layout, PLOTLY_CONFIG).then((gd: PlotlyHTMLElement) => {
      if (!alive) return;
      gd.on('plotly_legendclick', (e: LegendClickEvent) => {
        const role = figure.roles[e.curveNumber];
        if (role?.kind !== 'legend-spectrum') return false;
        if (spectraOff.has(role.spectrumId)) spectraOff.delete(role.spectrumId);
        else spectraOff.add(role.spectrumId);
        applyVisibility();
        return false;
      });
      gd.on('plotly_legenddoubleclick', () => false);
      applyRef.current = applyVisibility;
      if (spectraOff.size > 0 || hiddenSensorsRef.current.size > 0) applyVisibility();
    });
    return () => {
      alive = false;
      applyRef.current = null;
      Plotly.purge(el);
    };
  }, [figure, sensors, yLabel, height]);

  useEffect(() => {
    hiddenSensorsRef.current = hiddenSensors;
    applyRef.current?.();
  }, [hiddenSensors]);

  return <div ref={ref} style={{ width: '100%' }} />;
}

/** Sensor summaries under the resampled plot, with a band-by-band table. */
function SensorBandDetails({
  sensors,
  hiddenSensors,
  onToggleSensor,
}: {
  sensors: SensorDefinition[];
  hiddenSensors: Set<string>;
  onToggleSensor: (id: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const several = sensors.length > 1;
  return (
    <div className="px-4 pb-2.5 pt-1 border-t border-gray-100">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        {sensors.map((sensor, i) => {
          const fwhms = sensor.bands.map((b) => b.fwhm * 1000);
          const hidden = hiddenSensors.has(sensor.id);
          const summary = (
            <>
              <span aria-hidden className="text-indigo-400 mr-1">{sensorStyle(i).glyph}</span>
              <span className={`font-medium ${hidden ? 'text-gray-400 line-through' : 'text-gray-700'}`}>{sensor.name}</span>
              <span className="ml-1">
                {sensor.bands.length} bands · {(sensor.wavelengthMin * 1000).toFixed(0)}–{(sensor.wavelengthMax * 1000).toFixed(0)} nm · FWHM{' '}
                {Math.min(...fwhms).toFixed(1)}–{Math.max(...fwhms).toFixed(1)} nm
              </span>
            </>
          );
          // With several sensors each summary also shows or hides that
          // sensor's traces (the legend lists spectra only).
          return several ? (
            <button
              key={sensor.id}
              onClick={() => onToggleSensor(sensor.id)}
              aria-pressed={!hidden}
              title={hidden ? `Show ${sensor.name} on the plot` : `Hide ${sensor.name} on the plot`}
              className={`-mx-1 px-1 rounded text-[11px] whitespace-nowrap hover:bg-gray-100 ${hidden ? 'text-gray-400' : 'text-gray-500'}`}
            >
              {summary}
            </button>
          ) : (
            <span key={sensor.id} className="text-[11px] text-gray-500 whitespace-nowrap">
              {summary}
            </span>
          );
        })}
        <button
          onClick={() => setOpen(!open)}
          aria-expanded={open}
          className="ml-auto text-[11px] text-indigo-600 hover:text-indigo-800 whitespace-nowrap"
        >
          {open ? 'Hide band table' : 'Band table'}
        </button>
      </div>
      {open && (
        <div
          className="mt-2 grid gap-3"
          style={{ gridTemplateColumns: `repeat(auto-fit, minmax(${sensors.length > 2 ? 180 : 220}px, 1fr))` }}
        >
          {sensors.map((sensor, i) => (
            <div key={sensor.id} className="rounded-md border border-gray-100 bg-gray-50/60 p-2 min-w-0">
              <div className="flex items-baseline justify-between gap-2">
                <span className="text-xs font-semibold text-gray-800 truncate">
                  <span aria-hidden className="text-indigo-400 mr-1">{sensorStyle(i).glyph}</span>
                  {sensor.name}
                </span>
                <a
                  href={sensor.sourceUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-[10px] text-indigo-500 hover:text-indigo-700 truncate"
                  title={sensor.source}
                >
                  Source
                </a>
              </div>
              <p className="text-[10px] text-gray-500 truncate" title={sensor.description}>
                {sensor.description} ({sensor.group})
              </p>
              <table className="mt-1 w-full text-[10px] text-gray-600 tabular-nums">
                <thead className="text-gray-500">
                  <tr>
                    <th className="text-left font-medium">Band</th>
                    <th className="text-right font-medium">Centre (nm)</th>
                    <th className="text-right font-medium">FWHM (nm)</th>
                  </tr>
                </thead>
              </table>
              <div className="max-h-40 overflow-y-auto">
                <table className="w-full text-[10px] text-gray-600 tabular-nums">
                  <tbody>
                    {sensor.bands.map((band) => (
                      <tr key={band.name}>
                        <td className="text-left">{band.name}</td>
                        <td className="text-right">{(band.centerWavelength * 1000).toFixed(1)}</td>
                        <td className="text-right">{(band.fwhm * 1000).toFixed(1)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export default function SpectralChart() {
  const { state } = useAppContext();
  const { librarySpectra, selectedSensors, downsamplingEnabled, downsampledData } = state;

  const showResampled = downsamplingEnabled && selectedSensors.length > 0;
  const sideBySide = useMediaQuery('(min-width: 1280px)');
  const plotHeight = plotHeightFor(useViewportHeight());
  // Side by side, the original plot matches the resampled figure's height
  // (plot plus band strip) so the two cards line up.
  const originalHeight =
    showResampled && sideBySide ? plotHeight + bandStripPx(selectedSensors.length) : plotHeight;
  // Band shading on the original plot only for a single multispectral sensor:
  // several sensors' bands overlap into a blur, and the strip shows them anyway.
  const shadedSensor =
    showResampled && selectedSensors.length === 1 && !isHyperspectral(selectedSensors[0]) ? selectedSensors[0] : null;
  // Sensors whose resampled traces are hidden; only selected ones count, so
  // removing a sensor and adding it back shows it again.
  const [hiddenSensorIds, setHiddenSensorIds] = useState<string[]>([]);
  const selectedKey = selectedSensors.map((s) => s.id).join(',');
  const hiddenSensors = useMemo(() => {
    const selected = new Set(selectedKey.split(','));
    return new Set(hiddenSensorIds.filter((id) => selected.has(id)));
  }, [hiddenSensorIds, selectedKey]);
  const [prevSelectedKey, setPrevSelectedKey] = useState(selectedKey);
  if (prevSelectedKey !== selectedKey) {
    setPrevSelectedKey(selectedKey);
    setHiddenSensorIds((prev) => prev.filter((id) => selectedKey.split(',').includes(id)));
  }
  const yLabel = useMemo(() => yAxisLabel(librarySpectra), [librarySpectra]);
  const traceNames = useMemo(() => legendNames(librarySpectra), [librarySpectra]);

  // Original spectra traces
  const { originalTraces, sensorShapes } = useMemo(() => {
    const traces: Partial<PlotData>[] = [];
    const shapes: Partial<Shape>[] = [];

    librarySpectra.forEach((spectrum, idx) => {
      const color = COLORS[idx % COLORS.length];
      const { wavelengths, values } = toMicrometersWithValues(
        spectrum.wavelengths,
        spectrum.values,
        spectrum.wavelength_unit,
      );
      const cleanValues = values.map((v) => (isMissingValue(v) ? null : v));

      traces.push({
        x: wavelengths,
        y: cleanValues,
        type: 'scatter',
        mode: 'lines',
        name: traceNames[idx],
        line: { color, width: 1.5 },
        hovertemplate: '%{x:.4f} μm<br>%{y:.4f}<extra>%{fullData.name}</extra>',
      });
    });

    if (shadedSensor) {
      for (const band of shadedSensor.bands) {
        shapes.push({
          type: 'rect',
          xref: 'x',
          yref: 'paper',
          x0: band.centerWavelength - band.fwhm / 2,
          x1: band.centerWavelength + band.fwhm / 2,
          y0: 0,
          y1: 1,
          fillcolor: 'rgba(99, 102, 241, 0.06)',
          line: { width: 0 },
        });
      }
    }

    return { originalTraces: traces, sensorShapes: shapes };
  }, [librarySpectra, traceNames, shadedSensor]);

  const resampledFigure = useMemo(
    () =>
      showResampled
        ? buildResampledFigure(librarySpectra, traceNames, selectedSensors, downsampledData)
        : null,
    [showResampled, librarySpectra, traceNames, selectedSensors, downsampledData],
  );

  if (librarySpectra.length === 0) {
    return (
      <div className="bg-white rounded-lg border border-gray-200 p-8 text-center text-gray-400">
        <svg className="w-12 h-12 mx-auto mb-3 text-gray-300" fill="none" viewBox="0 0 24 24" stroke="currentColor">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5}
            d="M7 12l3-3 3 3 4-4M8 21l4-4 4 4M3 4h18M4 4h16v12a1 1 0 01-1 1H5a1 1 0 01-1-1V4z" />
        </svg>
        {state.libraryIds.length === 0 ? (
          <>
            <p className="text-sm font-medium">No spectra to visualize</p>
            <p className="text-xs mt-1">Add spectra to your library to see them plotted here</p>
          </>
        ) : state.libraryError ? (
          <p className="text-sm font-medium">The spectra could not be loaded (see the library below).</p>
        ) : (
          <p className="text-sm font-medium" role="status">Loading spectra…</p>
        )}
      </div>
    );
  }

  const totalBands = selectedSensors.reduce((n, s) => n + s.bands.length, 0);
  const toggleSensorVisibility = (id: string) =>
    setHiddenSensorIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));

  return (
    <div className={showResampled ? 'grid grid-cols-1 xl:grid-cols-2 gap-4' : ''}>
      {/* Original spectra plot */}
      <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
        <div className="px-4 pt-2 pb-0">
          <h4 className="text-xs font-medium text-gray-500 uppercase tracking-wider">
            Original Spectra
          </h4>
        </div>
        <ComparabilityNotice spectra={librarySpectra} />
        <Plot
          data={originalTraces}
          layout={{
            ...SHARED_LAYOUT,
            autosize: true,
            height: originalHeight,
            margin: MARGIN,
            xaxis: { ...AXIS, title: { text: 'Wavelength (μm)', font: { size: 11 } } },
            yaxis: { ...AXIS, title: { text: yLabel, font: { size: 11 } }, rangemode: 'tozero' },
            shapes: sensorShapes,
            legend: LEGEND,
          }}
          config={PLOTLY_CONFIG}
          useResizeHandler
          style={{ width: '100%' }}
        />
      </div>

      {/* Resampled plot with the band strip — direct Plotly API for reliable updates */}
      {showResampled && resampledFigure && (
        <div className="bg-white rounded-lg border border-gray-200 overflow-hidden flex flex-col">
          <div className="px-4 pt-2 pb-0">
            <h4 className="text-xs font-medium text-gray-500 uppercase tracking-wider truncate">
              Resampled to {selectedSensors.length === 1 ? selectedSensors[0].name : `${selectedSensors.length} sensors`}
              <span className="font-normal text-gray-400 ml-1 normal-case tracking-normal">
                ({totalBands} bands{selectedSensors.length > 1 ? ' in all' : ''})
              </span>
            </h4>
          </div>
          <ResampledPlot
            sensors={selectedSensors}
            figure={resampledFigure}
            yLabel={yLabel}
            plotHeight={plotHeight}
            hiddenSensors={hiddenSensors}
          />
          <div className="mt-auto">
            <SensorBandDetails
              sensors={selectedSensors}
              hiddenSensors={hiddenSensors}
              onToggleSensor={toggleSensorVisibility}
            />
          </div>
        </div>
      )}
    </div>
  );
}
