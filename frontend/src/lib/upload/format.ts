import { formatLength } from '../format';
import type { UploadProgress } from './resumableUpload';

/** "12.4 MB", "3.1 GB": decimal units, as file managers and the 10 GB limit speak. */
export function formatBytes(bytes: number): string {
  if (bytes < 1000) return `${Math.round(bytes)} B`;
  const units = ['kB', 'MB', 'GB', 'TB'];
  let value = bytes;
  let unit = -1;
  while (value >= 1000 && unit < units.length - 1) {
    value /= 1000;
    unit += 1;
  }
  return `${value >= 100 ? value.toFixed(0) : value.toFixed(1)} ${units[unit]}`;
}

export const formatSpeed = (bytesPerSecond: number): string => `${formatBytes(bytesPerSecond)}/s`;

/** The words for a hosted upload's stage. Numbers (percent, speed, time left) are shown beside it, not in it. */
export function stageLabel(p: UploadProgress): string {
  switch (p.phase) {
    case 'hashing':
      return 'Checking the file';
    case 'starting':
      return 'Starting';
    case 'uploading':
      return p.resumed && p.loaded > 0 && p.speed === 0 ? 'Continuing' : 'Uploading';
    case 'paused':
      return 'Paused';
    case 'finishing':
      return p.deduplicated ? 'Already uploaded' : 'Finishing';
    case 'done':
      return 'Done';
    case 'failed':
      return 'Stopped';
    case 'cancelled':
      return 'Cancelled';
  }
}

/** 0 to 1: the share of the stage that is done (hashing counts the bytes read, the rest the bytes stored). */
export function stageFraction(p: UploadProgress): number | null {
  if (p.total <= 0) return null;
  if (p.phase === 'hashing') return p.hashed / p.total;
  if (p.phase === 'starting') return null;
  if (p.phase === 'finishing') return p.deduplicated ? 1 : null;
  return p.loaded / p.total;
}

/** "12.4 MB/s, 3 min left" for the line under the bar; empty when there is nothing to say yet. */
export function speedLine(p: UploadProgress): string {
  if (p.phase !== 'uploading' || p.speed <= 0) return '';
  return p.eta === null
    ? formatSpeed(p.speed)
    : `${formatSpeed(p.speed)} · ${formatLength(p.eta)} left`;
}
