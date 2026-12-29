import { ApiError } from '../api/client';

/** The caps the server enforces (docs/hosted/capacity-model.md); the numbers in a message come from the upload's own `limits`. */
export interface Limits {
  max_bytes: number;
  max_duration_seconds: number;
  max_width: number;
  max_fps: number;
}

export const DEFAULT_LIMITS: Limits = {
  max_bytes: 10 * 1024 ** 3,
  max_duration_seconds: 6 * 3600,
  max_width: 4096,
  max_fps: 60,
};

const GB = 1024 ** 3;

function describeLimit(limit: unknown, limits: Limits): string {
  switch (limit) {
    case 'max_duration_seconds':
      return `longer than ${limits.max_duration_seconds / 3600} hours`;
    case 'max_width':
      return `wider than ${limits.max_width} px`;
    case 'max_fps':
      return `faster than ${limits.max_fps} frames per second`;
    default:
      return 'over a limit';
  }
}

/**
 * The words for an `upload.*` error. The server's own `message` and `fix` are the fallback; the codes a person can
 * act on get the numbers and the next step spelled out. The code and status are kept, so a test or a caller can still
 * branch on them.
 */
export function mapUploadError(cause: ApiError, limits: Limits = DEFAULT_LIMITS): ApiError {
  const make = (message: string, fix: string) =>
    new ApiError({
      code: cause.code,
      message,
      fix,
      status: cause.status,
      details: cause.details,
    });
  switch (cause.code) {
    case 'upload.too_large':
      return make(
        `This file is over the ${limits.max_bytes / GB} GB limit.`,
        'Trim it or export it at a lower quality, then add it again.',
      );
    case 'upload.limit_exceeded':
      return make(
        `This recording is ${describeLimit(cause.details?.limit, limits)}. Files can be up to ${limits.max_duration_seconds / 3600} hours, ${limits.max_width} px wide and ${limits.max_fps} frames per second.`,
        'Re-encode it within those limits, then add it again.',
      );
    case 'upload.unsupported_type':
    case 'upload.invalid_name':
    case 'upload.empty':
    case 'media.unreadable':
      return cause;
    case 'upload.checksum_mismatch':
      return make(
        'The file changed while it was being sent, so the copy was discarded.',
        'Wait until the recording has finished writing, then add it again.',
      );
    case 'upload.not_found':
    case 'upload.not_active':
      return make(
        'This upload is no longer on the server.',
        'Add the file again; what was sent before is reused when it can be.',
      );
    case 'upload.incomplete':
      return make(
        'Some parts did not arrive intact.',
        'Retry: only the missing parts are sent again.',
      );
    case 'upload.unsupported_backend':
      return make(
        'This server stores files locally, so uploads go in one piece.',
        'Reload the page and add the file again.',
      );
    default:
      return cause;
  }
}

/** A part (or the storage endpoint) failed in a way a retry will not fix, or ran out of retries. */
export function partError(
  part: number,
  status: number,
  attempts: number,
  retryable: boolean,
): ApiError {
  return new ApiError({
    code: retryable ? 'upload.part_failed' : 'upload.part_rejected',
    message: retryable
      ? `Part ${part} could not be sent after ${attempts} tries${status ? ` (storage answered ${status})` : ''}.`
      : `The storage refused part ${part} (HTTP ${status}).`,
    fix: retryable
      ? 'Check your connection and retry. What was sent already is kept, so it continues where it stopped.'
      : 'Add the file again. If it keeps happening, tell the person who runs this server.',
    status,
  });
}

export function networkError(): ApiError {
  return new ApiError({
    code: 'network',
    message: 'The server could not be reached.',
    fix: 'Check your connection, then retry. What was sent already is kept.',
    status: 0,
  });
}

export const cancelledError = () =>
  new ApiError({ code: 'cancelled', message: 'Cancelled.', fix: '', status: 0 });
