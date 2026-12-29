// Hashes a file off the main thread: the page stays responsive while a multi-GB recording is read. The file is passed
// by reference (a `File` is structured-cloneable without copying its bytes), and progress is posted back as it goes.
import { hashSliceable } from './sha256';

type Request = { file: File };

self.onmessage = async (event: MessageEvent<Request>) => {
  try {
    const sha256 = await hashSliceable(event.data.file, {
      onProgress: (done) => self.postMessage({ progress: done }),
    });
    self.postMessage({ sha256 });
  } catch (cause) {
    self.postMessage({ error: cause instanceof Error ? cause.message : String(cause) });
  }
};
