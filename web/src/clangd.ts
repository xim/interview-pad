import * as monaco from 'monaco-editor';
import ClangdWorker from './runners/clangd.worker?worker';

type Lang = 'c' | 'cpp';

// The stock client keeps its providers and document sync forever; this one can be torn down.
class Client extends monaco.lsp.MonacoLspClient {
  declare features: monaco.IDisposable;
  protected createFeatures() {
    return (this.features = super.createFeatures());
  }
  dispose() {
    const self = this as unknown as {
      _bridge: monaco.IDisposable & { _managedModels: Map<unknown, monaco.IDisposable> };
      _capabilitiesRegistry: monaco.IDisposable;
    };
    this.features.dispose();
    for (const m of self._bridge._managedModels.values()) m.dispose();
    self._bridge.dispose();
    self._capabilitiesRegistry.dispose();
    monaco.editor.removeAllMarkers('lsp');
  }
}

let current: { lang: Lang; worker: Worker; client: Client; port: MessagePort } | undefined;
let config: { flags?: Record<Lang, string[]>; completion?: boolean } = {};

// Only the selected language's clangd runs: its stdlib index is shared by all files, so C++'s would leak into C.
export function useClangd(lang: Lang | undefined, onStatus: (text: string) => void) {
  if (current?.lang === lang) return;
  if (current) {
    current.client.dispose();
    current.port.close();
    current.worker.terminate();
    current = undefined;
    onStatus('');
    delete document.documentElement.dataset.clangdAnalyzed;
  }
  if (!lang) return;
  const worker = new ClangdWorker();
  worker.onmessage = ({ data }) => {
    if ('status' in data) onStatus(data.status);
    // for the e2e test: a count of analyses, present while clangd has parsed the latest text of each document
    if (data.analyzed === null) delete document.documentElement.dataset.clangdAnalyzed;
    else if ('analyzed' in data) document.documentElement.dataset.clangdAnalyzed = data.analyzed;
  };
  const lsp = new MessageChannel();
  worker.postMessage({ port: lsp.port2, init: new URL('clangd/', document.baseURI).href, lang, ...config }, [lsp.port2]);
  lsp.port1.start();
  // the transport only needs postMessage/addEventListener, which a MessagePort has
  const client = new Client(monaco.lsp.createTransportToWorker(lsp.port1 as unknown as Worker));
  current = { lang, worker, client, port: lsp.port1 };
}

// Remembered for later starts.
export function configureClangd(patch: typeof config) {
  config = { ...config, ...patch };
  current?.worker.postMessage(patch);
}
