import {
  abortUploadApiV1UploadsUploadIdDelete,
  completeUploadApiV1UploadsUploadIdCompletePost,
  getUploadApiV1UploadsUploadIdGet,
  getUploadPartsApiV1UploadsUploadIdPartsPost,
  registerAssetApiV1AssetsRegisterPost,
  startUploadApiV1UploadsPost,
  type AssetOut,
} from '../api/client';
import { hashFile } from './hashFile';
import { localResumeStore } from './resumeStore';
import {
  ResumableUpload,
  type UploadApi,
  type UploadOptions as ResumableOptions,
  type UploadProgress,
} from './resumableUpload';
import { xhrTransport } from './xhrTransport';

/** `UploadApi` over the generated client: the cookie, CSRF header and error mapping come from `client.ts`. */
export const uploadApi: UploadApi = {
  start: async (body) => (await startUploadApiV1UploadsPost({ body })).data,
  status: async (id) => (await getUploadApiV1UploadsUploadIdGet({ path: { upload_id: id } })).data,
  partUrls: async (id, numbers) =>
    (
      await getUploadPartsApiV1UploadsUploadIdPartsPost({
        path: { upload_id: id },
        body: { part_numbers: numbers },
      })
    ).data.parts,
  complete: async (id) =>
    (await completeUploadApiV1UploadsUploadIdCompletePost({ path: { upload_id: id } })).data,
  abort: async (id) => {
    await abortUploadApiV1UploadsUploadIdDelete({ path: { upload_id: id } });
  },
  register: async (mediaId) =>
    (await registerAssetApiV1AssetsRegisterPost({ body: { path: mediaId } })).data,
};

export const resumeStore = localResumeStore();

export interface UploadControls {
  pause(): void;
  resume(): void;
}

export interface HostedUploadOptions extends ResumableOptions {
  signal?: AbortSignal;
  onControls?: (controls: UploadControls) => void;
  onState?: (progress: UploadProgress) => void;
}

/** Send `file` to the object store and register it as an asset (the hosted counterpart of `uploadFile`). */
export function hostedUpload(file: File, options: HostedUploadOptions = {}): Promise<AssetOut> {
  const upload = new ResumableUpload(
    file,
    { api: uploadApi, transport: xhrTransport(), hash: hashFile, store: resumeStore },
    { folder: options.folder, onChange: options.onState },
  );
  options.onControls?.({ pause: () => upload.pause(), resume: () => upload.resume() });
  if (options.signal?.aborted) upload.cancel();
  else options.signal?.addEventListener('abort', () => upload.cancel(), { once: true });
  return upload.run();
}
