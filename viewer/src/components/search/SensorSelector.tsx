import { useState, useRef, useEffect } from 'react';
import { useAppContext } from '../../state/AppContext';
import { SENSOR_GROUPS } from '../../constants/sensors';
import { HYPERSPECTRAL_BAND_THRESHOLD } from '../../constants/sources';
import { sensorStyle } from '../../constants/sensor-styles';
import type { SensorDefinition } from '../../types/sensors';

function SensorOption({
  sensor,
  selected,
  onToggle,
}: {
  sensor: SensorDefinition;
  selected: boolean;
  onToggle: () => void;
}) {
  const isHyper = sensor.bands.length > HYPERSPECTRAL_BAND_THRESHOLD;
  return (
    <label
      className={`w-full flex items-start gap-2.5 px-3 py-2 cursor-pointer transition-colors ${
        selected
          ? 'bg-indigo-50 border-l-2 border-indigo-500'
          : 'hover:bg-gray-50 border-l-2 border-transparent'
      }`}
    >
      <input
        type="checkbox"
        checked={selected}
        onChange={onToggle}
        className="mt-0.5 w-3.5 h-3.5 rounded text-indigo-600 flex-shrink-0"
      />
      <span className="min-w-0 flex-1">
        <span className="flex items-center justify-between gap-2">
          <span className={`text-sm font-medium ${selected ? 'text-indigo-700' : 'text-gray-800'}`}>
            {sensor.name}
          </span>
          {isHyper && (
            <span className="flex-shrink-0 px-1.5 py-0.5 text-[9px] font-medium rounded-full bg-violet-100 text-violet-600">
              Hyperspectral
            </span>
          )}
        </span>
        <span className="mt-0.5 flex items-center gap-2 text-[10px] text-gray-500">
          <span>{sensor.bands.length} bands</span>
          <span className="text-gray-300">&middot;</span>
          <span>{(sensor.wavelengthMin * 1000).toFixed(0)}–{(sensor.wavelengthMax * 1000).toFixed(0)} nm</span>
          <span className="text-gray-300">&middot;</span>
          <span>{sensor.description.match(/\(([^)]+)\)/)?.[1] ?? ''}</span>
        </span>
      </span>
    </label>
  );
}

/** Multi-select: every chosen sensor gets its own resampled traces and band row. */
export default function SensorSelector() {
  const { state, dispatch } = useAppContext();
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    function handleClickOutside(e: MouseEvent) {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    }
    function handleKey(e: KeyboardEvent) {
      if (e.key === 'Escape') setOpen(false);
    }
    if (open) {
      document.addEventListener('mousedown', handleClickOutside);
      document.addEventListener('keydown', handleKey);
    }
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      document.removeEventListener('keydown', handleKey);
    };
  }, [open]);

  const selected = state.selectedSensors;
  const selectedIds = new Set(selected.map((s) => s.id));
  const toggle = (sensor: SensorDefinition) => dispatch({ type: 'TOGGLE_SENSOR', sensor });

  return (
    <div ref={containerRef} className="relative">
      <h3 id="filter-sensor" className="text-xs font-medium text-gray-600 uppercase tracking-wider">
        Satellite Sensors
      </h3>

      {/* Trigger button */}
      <button
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        aria-labelledby="filter-sensor"
        className={`mt-1.5 w-full flex items-center justify-between gap-2 px-3 py-2 text-sm bg-white
                    border rounded-lg transition-colors text-left
                    ${open ? 'border-indigo-400 ring-2 ring-indigo-500/20' : 'border-gray-200 hover:border-gray-300'}`}
      >
        {selected.length === 0 ? (
          <span className="text-gray-400">No sensor (show all spectra)</span>
        ) : selected.length === 1 ? (
          <span className="min-w-0 truncate">
            <span className="font-medium text-gray-800">{selected[0].name}</span>
            <span className="ml-1.5 text-xs text-gray-400">{selected[0].bands.length} bands</span>
          </span>
        ) : (
          <span className="min-w-0 truncate">
            <span className="font-medium text-gray-800">{selected.length} sensors</span>
            <span className="ml-1.5 text-xs text-gray-400">
              {selected.reduce((n, s) => n + s.bands.length, 0)} bands
            </span>
          </span>
        )}
        <svg
          className={`w-4 h-4 text-gray-400 flex-shrink-0 transition-transform ${open ? 'rotate-180' : ''}`}
          fill="none" viewBox="0 0 24 24" stroke="currentColor" aria-hidden
        >
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
        </svg>
      </button>

      {/* Dropdown panel: stays open while ticking several sensors */}
      {open && (
        <div className="absolute z-30 mt-1 w-full bg-white border border-gray-200 rounded-lg shadow-lg
                        max-h-[min(420px,60vh)] overflow-y-auto">
          <div className="sticky top-0 z-10 flex items-center justify-between gap-2 px-3 py-1.5 bg-white border-b border-gray-100">
            <span className="text-[11px] text-gray-500">
              {selected.length === 0 ? 'Pick one or more' : `${selected.length} selected`}
            </span>
            <span className="flex items-center gap-2">
              <button
                onClick={() => dispatch({ type: 'SET_SENSORS', sensors: [] })}
                disabled={selected.length === 0}
                className="text-[11px] text-gray-500 hover:text-red-600 disabled:opacity-40 disabled:hover:text-gray-500"
              >
                Clear
              </button>
              <button
                onClick={() => setOpen(false)}
                className="px-2 py-0.5 text-[11px] font-medium text-white bg-indigo-600 rounded hover:bg-indigo-700"
              >
                Done
              </button>
            </span>
          </div>

          {SENSOR_GROUPS.map((group) => (
            <div key={group.label} role="group" aria-label={group.label}>
              <div className="px-3 py-1.5 bg-gray-50 border-b border-gray-100">
                <span className="text-[10px] font-semibold text-gray-500 uppercase tracking-wider">
                  {group.label}
                </span>
              </div>
              {group.sensors.map((sensor) => (
                <SensorOption
                  key={sensor.id}
                  sensor={sensor}
                  selected={selectedIds.has(sensor.id)}
                  onToggle={() => toggle(sensor)}
                />
              ))}
            </div>
          ))}
        </div>
      )}

      {/* Chosen sensors, each removable; the symbol matches its resampled traces */}
      {selected.length > 0 && (
        <>
          <ul className="mt-1.5 flex flex-wrap gap-1" aria-label="Selected sensors">
            {selected.map((sensor, i) => (
              <li
                key={sensor.id}
                className="inline-flex items-center gap-1 pl-1.5 pr-1 py-0.5 text-[11px] bg-indigo-50 text-indigo-700 rounded-md border border-indigo-100"
                title={`${sensor.bands.length} bands, ${(sensor.wavelengthMin * 1000).toFixed(0)}–${(sensor.wavelengthMax * 1000).toFixed(0)} nm`}
              >
                <span aria-hidden className="text-indigo-400">{sensorStyle(i).glyph}</span>
                {sensor.name}
                <button
                  onClick={() => toggle(sensor)}
                  aria-label={`Remove ${sensor.name}`}
                  className="p-0.5 rounded hover:text-indigo-900 hover:bg-indigo-100"
                >
                  <svg className="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor" aria-hidden>
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
                  </svg>
                </button>
              </li>
            ))}
          </ul>
          <p className="mt-1 text-[11px] text-gray-500">Showing reflectance spectra only.</p>
        </>
      )}
    </div>
  );
}
