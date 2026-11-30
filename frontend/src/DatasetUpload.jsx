import HelpTip from "./HelpTip";
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api, errorMessage } from "./api";
import { useAuth } from "./auth";
import { useResource } from "./queries";
import Icon from "./Icon";
import { Notice, QueryError } from "./ui";
const fields = [
  "InvoiceNo",
  "StockCode",
  "Quantity",
  "Description",
  "InvoiceDate",
  "UnitPrice",
  "Country",
];
export default function DatasetUpload({ onReady, onNavigate }) {
  const ownerId = useAuth()?.user?.id;
  const jobKey = ownerId ? `retailUpload:${ownerId}` : null;
  const configuration = useResource(["upload-config"], "/upload-config");
  const [name, setName] = useState(""),
    [description, setDescription] = useState(""),
    [file, setFile] = useState(null),
    [stage, setStage] = useState(0),
    [preview, setPreview] = useState(null),
    [mapping, setMapping] = useState({}),
    [busy, setBusy] = useState(false),
    [status, setStatus] = useState(""),
    [progress, setProgress] = useState(null),
    [error, setError] = useState(""),
    [ready, setReady] = useState(null),
    [excludeC, setExcludeC] = useState(true),
    [dragging, setDragging] = useState(false);
  const input = useRef(null),
    inFlight = useRef(false),
    pollAbort = useRef(null),
    client = useQueryClient();
  const max = configuration.data?.max_bytes;
  const mappedValues = Object.values(mapping).filter(Boolean);
  const mappingValid =
    fields.slice(0, 3).every((field) => mapping[field]) &&
    new Set(mappedValues).size === mappedValues.length;
  useEffect(() => {
    if (!jobKey || inFlight.current) return;
    let saved;
    try { saved = localStorage.getItem(jobKey); } catch { return; }
    if (!saved) return;
    let active = true;
    const controller = new AbortController();
    pollAbort.current = controller;
    inFlight.current = true;
    setBusy(true);
    setStage(2);
    setStatus("Checking saved processing job…");
    waitForProcessing({ dataset_id: saved, processing_status: "Processing" }, controller.signal)
      .then(async (completed) => {
        if (!active) return;
        setReady(completed);
        setStage(3);
        onReady(completed);
        try { localStorage.removeItem(jobKey); } catch { /* optional */ }
        await client.invalidateQueries({ predicate: (q) => q.queryKey[1] === "datasets" });
      })
      .catch((failure) => {
        if (!active) return;
        setError(errorMessage(failure));
        if (failure.code === "DATASET_PROCESSING_FAILED") {
          try { localStorage.removeItem(jobKey); } catch { /* optional */ }
        }
      })
      .finally(() => {
        if (pollAbort.current === controller) pollAbort.current = null;
        if (active) { setBusy(false); setStatus(""); inFlight.current = false; }
      });
    return () => { active = false; controller.abort(); inFlight.current = false; };
  }, [jobKey]);
  useEffect(() => () => pollAbort.current?.abort(), []);
  function choose(next) {
    if (busy || !next) return;
    setError("");
    setPreview(null);
    setMapping({});
    setExcludeC(true);
    setReady(null);
    setStage(0);
    setProgress(null);
    const extension = next.name.split(".").pop().toLowerCase();
    if (!["csv", "xlsx", "zip"].includes(extension)) {
      setError("Select a CSV or XLSX file; ZIP archives are also accepted.");
      return;
    }
    if (next.size === 0) {
      setError("The selected file is empty.");
      return;
    }
    if (max && next.size > max) {
      setError(
        `Select a file smaller than ${(max / 1024 ** 2).toFixed(0)} MiB.`,
      );
      return;
    }
    setFile(next);
    if (!name)
      setName(
        next.name
          .replace(/\.[^.]+$/, "")
          .replaceAll("_", " ")
          .slice(0, 200),
      );
  }
  async function waitForProcessing(dataset, signal) {
    const initialStatus = String(dataset?.processing_status || "").toLowerCase();
    if (!dataset?.dataset_id || initialStatus === "ready") return dataset;
    if (initialStatus === "failed") {
      const terminal = new Error(
        dataset.processing_error ||
          "Dataset processing failed without a reported reason. Upload the file again.",
      );
      terminal.code = "DATASET_PROCESSING_FAILED";
      throw terminal;
    }
    if (initialStatus !== "processing" && initialStatus !== "queued") return dataset;
    let transientFailures = 0;
    const pollIntervalMs = 5000;
    const pollLimit = Math.ceil(
      (((configuration.data?.job_timeout_seconds || 1800) + 180) * 1000) /
        pollIntervalMs,
    );
    for (let attempt = 0; attempt < pollLimit; attempt += 1) {
      if (signal?.aborted) return null;
      try {
        const { data } = await api.get(`/datasets/${dataset.dataset_id}/summary`, {
          timeout: 20000,
          signal,
        });
        transientFailures = 0;
        const processingStatus = String(data.processing_status || "").toLowerCase();
        if (processingStatus === "ready") return data;
        if (processingStatus === "failed") {
          const terminal = new Error(
            data.processing_error ||
              "Dataset processing failed without a reported reason. Upload the file again.",
          );
          terminal.code = "DATASET_PROCESSING_FAILED";
          // Terminal application failures must bypass the transient-network
          // recovery path and stop polling immediately.
          throw terminal;
        }
        const rows = Number.isFinite(data.processing_rows) && data.processing_rows > 0
          ? ` · ${data.processing_rows.toLocaleString()} rows`
          : "";
        setStatus(data.processing_stage ? `${data.processing_stage} dataset${rows}…` : `Processing dataset${rows}…`);
      } catch (pollError) {
        if (signal?.aborted) return null;
        if (pollError.code === "DATASET_PROCESSING_FAILED") throw pollError;
        if (pollError.response && pollError.response.status < 500) throw pollError;
        transientFailures += 1;
        if (transientFailures >= 5) throw pollError;
        setStatus("Reconnecting to processing job…");
      }
      await new Promise((resolve) => setTimeout(resolve, Math.min(pollIntervalMs * 2 ** transientFailures, 15000)));
    }
    throw new Error("Dataset processing is taking longer than expected. Check the dataset status and retry if it failed.");
  }
  async function action(e) {
    e.preventDefault();
    if (inFlight.current || !file) return;
    inFlight.current = true;
    setBusy(true);
    setError("");
    setProgress(null);
    const extension = file.name.split(".").pop().toLowerCase();
    try {
      if (stage === 0) {
        setStatus("Validating file…");
        const { data } = await api.post("/datasets/preview", file, {
          params: { format: extension },
          headers: { "Content-Type": "application/octet-stream" },
          timeout: 150000,
        });
        setPreview(data);
        setMapping(data.mapping || {});
        setStage(1);
      } else {
        setStatus("Uploading dataset…");
        const { data } = await api.post("/datasets", file, {
          params: {
            format: extension,
            name: name.trim(),
            description,
            mapping: JSON.stringify(mapping),
            exclude_c_prefixed_transactions: excludeC,
          },
          headers: { "Content-Type": "application/octet-stream" },
          timeout: 150000,
          onUploadProgress: (event) => {
            if (event.total)
              setProgress(Math.round((event.loaded / event.total) * 100));
            if (event.loaded >= event.total) setStatus("Processing dataset…");
          },
        });
        setStage(2);
        if (jobKey) {
          try { localStorage.setItem(jobKey, data.dataset_id); } catch { /* optional */ }
        }
        const controller = new AbortController();
        pollAbort.current = controller;
        const completed = await waitForProcessing(data, controller.signal);
        if (pollAbort.current === controller) pollAbort.current = null;
        if (!completed) return;
        if (jobKey) {
          try { localStorage.removeItem(jobKey); } catch { /* optional */ }
        }
        setReady(completed);
        setStage(3);
        onReady(completed);
        await client.invalidateQueries({
          predicate: (q) => q.queryKey[1] === "datasets",
        });
      }
    } catch (e) {
      if (e.code === "DATASET_PROCESSING_FAILED" && jobKey) {
        try { localStorage.removeItem(jobKey); } catch { /* optional */ }
      }
      setError(errorMessage(e));
    } finally {
      setBusy(false);
      inFlight.current = false;
      setStatus("");
    }
  }
  return (
    <div className="upload-layout">
      <section className="panel upload-main">
        <div className="upload-panel-actions">
          <button type="button" className="button secondary" onClick={() => onNavigate(1)}>
            <Icon name="database" />
            Back to Datasets
          </button>
        </div>
        <ol className="upload-steps" aria-label="Upload steps">
          {["Select file", "Validate & map", "Processing", "Ready"].map(
            (title, i) => (
              <li
                key={title}
                aria-current={
                  i === (busy && stage === 1 ? 2 : stage) ? "step" : undefined
                }
              >
                <span>{i < stage ? "✓" : i + 1}</span>
                {title}
              </li>
            ),
          )}
        </ol>
        {configuration.isError && <QueryError query={configuration} />}
        <form onSubmit={action}>
          {stage === 3 ? (
            <div className="upload-success">
              <span className="success-mark">
                <Icon name="check" />
              </span>
              <h2>Dataset ready for mining</h2>
              <p>{ready.name}</p>
              <div className="dataset-stat-row">
                {[
                  ["Eligible baskets", ready.basket_count],
                  ["Products", ready.summary.product_count],
                  ["Cleaned rows", ready.summary.cleaned_records],
                ].map(([t, v]) => (
                  <div key={t}>
                    <span className="muted">{t}</span>
                    <strong>{v.toLocaleString()}</strong>
                  </div>
                ))}
              </div>
              <div className="button-group">
                <button
                  type="button"
                  className="button secondary"
                  onClick={() => onNavigate(1)}
                >
                  View in Datasets
                </button>
                <button
                  type="button"
                  className="button primary"
                  onClick={() => onNavigate(3)}
                >
                  Start Mining →
                </button>
              </div>
            </div>
          ) : (
            <>
              <label>
                <span>Dataset name</span>
                <input
                  required
                  maxLength={200}
                  value={name}
                  disabled={busy}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="For example, November retail transactions"
                />
              </label>
              <label>
                <span>Description (optional)</span>
                <textarea
                  maxLength={1000}
                  value={description}
                  disabled={busy}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Describe the source and purpose of this dataset"
                  rows={2}
                />
              </label>
              {stage === 2 && !preview ? (
                <div className="mapping-stage">
                  <h2>Processing saved dataset</h2>
                  <p className="muted">The upload was accepted before this page was refreshed. Its current stage is shown below.</p>
                </div>
              ) : stage === 0 ? (
                <>
                  <div
                    className="file-dropzone"
                    data-dragging={dragging}
                    onDragOver={(e) => {
                      e.preventDefault();
                      if (!busy) setDragging(true);
                    }}
                    onDragLeave={() => setDragging(false)}
                    onDrop={(e) => {
                      e.preventDefault();
                      setDragging(false);
                      choose(e.dataTransfer.files[0]);
                    }}
                  >
                    <Icon name="upload" />
                    <strong>Drag and drop a file here</strong>
                    <span className="muted">
                      CSV, XLSX, or ZIP ·{" "}
                      {max
                        ? `Maximum ${(max / 1024 ** 2).toFixed(0)} MiB`
                        : "Checking upload limit…"}
                    </span>
                    <input
                      ref={input}
                      type="file"
                      className="sr-only"
                      accept=".csv,.xlsx,.zip"
                      aria-label="Transaction file"
                      disabled={busy}
                      onChange={(e) => choose(e.target.files[0])}
                    />
                    <button
                      type="button"
                      className="button secondary"
                      disabled={busy}
                      onClick={() => input.current.click()}
                    >
                      Browse File
                    </button>
                  </div>
                  {file && (
                    <div className="selected-file">
                      <Icon name="report" />
                      <div>
                        <strong>{file.name}</strong>
                        <small>
                          {(file.size / 1024).toFixed(1)} KiB · Selected
                        </small>
                      </div>
                      <button
                        type="button"
                        className="icon-button"
                        aria-label="Remove selected file"
                        disabled={busy}
                        onClick={() => {
                          setFile(null);
                          setPreview(null);
                          setMapping({});
                          setError("");
                          input.current.value = "";
                        }}
                      >
                        <Icon name="close" />
                      </button>
                    </div>
                  )}
                </>
              ) : (
                <div className="mapping-stage">
                  <h2>Preview and map columns</h2>
                  <p className="muted">
                    Confirm each source column. InvoiceNo, StockCode and
                    Quantity are required; other fields are optional.
                  </p>
                  <p className="muted">
                    Detected format: {(preview.detected_format || "unknown").toUpperCase()}
                  </p>
                  <div className="column-mapping">
                    {fields.map((target, i) => (
                      <label key={target}>
                        <span>
                          {target}
                          {i < 3 ? " *" : " (optional)"}
                        </span>
                        <select
                          value={mapping[target] || ""}
                          disabled={busy}
                          required={i < 3}
                          onChange={(e) =>
                            setMapping((m) => ({
                              ...m,
                              [target]: e.target.value,
                            }))
                          }
                        >
                          <option value="">
                            {i < 3 ? "Select column" : "Not mapped"}
                          </option>
                          {preview.columns.map((h) => (
                            <option
                              value={h}
                              key={h}
                              disabled={Object.entries(mapping).some(
                                ([other, value]) => other !== target && value === h,
                              )}
                            >
                              {h}
                            </option>
                          ))}
                        </select>
                      </label>
                    ))}
                  </div>
                  <div className="muted" role="status">
                    {fields.slice(0, 3).every((field) => mapping[field]) &&
                    new Set(Object.values(mapping).filter(Boolean)).size ===
                      Object.values(mapping).filter(Boolean).length
                      ? "Mapping is valid. All required fields are ready."
                      : "Select each required source column exactly once."}
                  </div>
                  <label>
                    <input
                      type="checkbox"
                      checked={excludeC}
                      disabled={busy}
                      onChange={(event) => setExcludeC(event.target.checked)}
                    />
                    Treat transaction IDs beginning with C as cancellations
                  </label>
                  <div
                    className="table-scroll"
                    tabIndex="0"
                    role="region"
                    aria-label="Sample transaction rows"
                  >
                    <table>
                      <caption>
                        Preview · first {preview.sample.length} rows
                      </caption>
                      <thead>
                        <tr>
                          {preview.columns.map((h) => (
                            <th key={h}>{h}</th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {preview.sample.map((r, i) => (
                          <tr key={i}>
                            {r.map((c, j) => (
                              <td key={j}>{c}</td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
              {error && <Notice kind="error">{error}</Notice>}
              {busy && (
                <div className="upload-progress" role="status">
                  <span className="spinner" />
                  {status}
                  {progress != null && status === "Uploading dataset…" && (
                    <>
                      <progress max={100} value={progress} />
                      <span>{progress}% transferred</span>
                    </>
                  )}
                </div>
              )}
              <div className="form-actions">
                {stage === 1 || (stage === 2 && error) ? (
                  <button
                    type="button"
                    className="button secondary"
                    disabled={busy}
                    onClick={() => {
                      setStage(0);
                      setPreview(null);
                      setMapping({});
                      setExcludeC(true);
                      setReady(null);
                      setError("");
                      setStatus("");
                    }}
                  >
                    Choose another file
                  </button>
                ) : (
                  <span className="muted">
                    Files and results are private to your account.
                  </span>
                )}
                <button
                  type="submit"
                  className="button primary"
                  disabled={busy || !file || !max || (stage === 1 && !mappingValid) || (stage === 2 && !preview)}
                >
                  {busy ? (
                    <>
                      <span className="spinner" />
                      {status}
                    </>
                  ) : stage === 0 ? (
                    "Validate & Continue"
                  ) : stage === 2 && !preview ? (
                    "Processing saved job"
                  ) : (
                    "Upload & Process"
                  )}
                </button>
              </div>
            </>
          )}
        </form>
      </section>
      <aside className="upload-guide compact-upload-guide">
        <div className="compact-help-row">
          <span>Dataset requirements</span>
          <HelpTip label="Dataset requirements">
            One row per product line in a transaction. InvoiceNo identifies the transaction, StockCode identifies the product, and Quantity must be positive. Optional columns: Description, InvoiceDate, UnitPrice, Country. CustomerID is not required. Alternative names can be mapped in the next step. Formula cells and macro-enabled workbooks are unsupported.
          </HelpTip>
        </div>
        <div className="compact-help-row">
          <span>Example files</span>
          <HelpTip label="Example files">Deterministic synthetic transactions with independently verifiable product combinations.</HelpTip>
        </div>
        <div className="button-group">
          <a className="button secondary" href="/examples/synthetic-retail.csv" download><Icon name="download" />Example CSV</a>
          <a className="button secondary" href="/examples/synthetic-retail.xlsx" download><Icon name="download" />Example XLSX</a>
        </div>
      </aside>
    </div>
  );
}
