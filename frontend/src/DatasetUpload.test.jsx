import {
  render,
  screen,
  fireEvent,
  waitFor,
  cleanup,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, afterEach, it, expect, vi } from "vitest";
import DatasetUpload from "./DatasetUpload";
import { api } from "./api";
vi.mock("./auth", () => ({ useAuth: () => ({ user: { id: "planner-fixture" } }) }));
vi.mock("./api", async (original) => ({
  ...(await original()),
  api: { get: vi.fn(), post: vi.fn() },
}));
const renderUpload = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <DatasetUpload onReady={vi.fn()} onNavigate={vi.fn()} />
    </QueryClientProvider>,
  );
beforeEach(() => {
  localStorage.clear();
  api.get.mockResolvedValue({ data: { max_bytes: 52428800 } });
  api.post.mockReset();
});
it("restores a queued job after refresh and stops on Ready", async () => {
  localStorage.setItem("retailUpload:planner-fixture", "saved-job");
  api.get.mockImplementation((path) =>
    path.includes("upload-config")
      ? Promise.resolve({ data: { max_bytes: 52428800 } })
      : Promise.resolve({ data: {
          dataset_id: "saved-job", name: "Recovered", processing_status: "Ready",
          basket_count: 2, summary: { product_count: 2, cleaned_records: 2 },
        } }),
  );
  renderUpload();
  await screen.findByText("Dataset ready for mining");
  expect(localStorage.getItem("retailUpload:planner-fixture")).toBeNull();
  expect(api.get).toHaveBeenCalledWith("/datasets/saved-job/summary", expect.any(Object));
});
it("cancels a saved job request when the upload screen closes", async () => {
  localStorage.setItem("retailUpload:planner-fixture", "saved-job");
  api.get.mockImplementation((path, options) =>
    path.includes("upload-config")
      ? Promise.resolve({ data: { max_bytes: 52428800 } })
      : new Promise((_, reject) => options.signal.addEventListener("abort", () => {
          reject(Object.assign(new Error("canceled"), { code: "ERR_CANCELED" }));
        })),
  );
  const view = renderUpload();
  await waitFor(() => expect(api.get).toHaveBeenCalledWith(
    "/datasets/saved-job/summary", expect.objectContaining({ signal: expect.any(AbortSignal) }),
  ));
  const signal = api.get.mock.calls.find(([path]) => path.includes("saved-job"))[1].signal;
  view.unmount();
  expect(signal.aborted).toBe(true);
  expect(localStorage.getItem("retailUpload:planner-fixture")).toBe("saved-job");
});
afterEach(cleanup);
it("maps aliases explicitly, uploads only on confirmation and prevents duplicate submissions", async () => {
  let complete;
  api.post.mockImplementation((path) =>
    path.endsWith("preview")
      ? Promise.resolve({
          data: {
            columns: ["TransactionID", "ProductID", "Quantity"],
            sample: [["1", "A", "1"]],
            mapping: {
              InvoiceNo: "TransactionID",
              StockCode: "ProductID",
              Quantity: "Quantity",
            },
          },
        })
      : new Promise((resolve) => {
          complete = resolve;
        }),
  );
  renderUpload();
  await waitFor(() =>
    expect(screen.getByText(/Maximum 50 MiB/)).toBeInTheDocument(),
  );
  fireEvent.change(screen.getByLabelText("Transaction file"), {
    target: {
      files: [
        new File(
          ["TransactionID,ProductID,Quantity\n1,A,1\n2,B,1"],
          "synthetic.csv",
          { type: "text/csv" },
        ),
      ],
    },
  });
  fireEvent.click(screen.getByRole("button", { name: "Validate & Continue" }));
  await screen.findByText("Preview and map columns");
  expect(screen.getByLabelText("InvoiceNo *")).toHaveValue("TransactionID");
  fireEvent.click(screen.getByLabelText("Treat transaction IDs beginning with C as cancellations"));
  expect(api.post).toHaveBeenCalledTimes(1);
  const upload = screen.getByRole("button", { name: "Upload & Process" });
  fireEvent.click(upload);
  fireEvent.click(upload);
  await waitFor(() => expect(api.post).toHaveBeenCalledTimes(2));
  expect(api.post.mock.calls[1][2].params.exclude_c_prefixed_transactions).toBe(false);
  expect(
    screen.getByRole("button", { name: /Uploading dataset/ }),
  ).toBeDisabled();
  complete({
    data: {
      dataset_id: "test",
      name: "Synthetic",
      basket_count: 2,
      summary: { product_count: 2, cleaned_records: 2 },
    },
  });
  await screen.findByText("Dataset ready for mining");
});
it("retains file and form values after a recoverable validation error", async () => {
  api.post.mockRejectedValue(new Error("offline"));
  renderUpload();
  await screen.findByText(/Maximum 50 MiB/);
  fireEvent.change(screen.getByLabelText("Dataset name"), {
    target: { value: "Private seasonal source" },
  });
  fireEvent.change(screen.getByLabelText("Transaction file"), {
    target: { files: [new File(["bad"], "retail.csv")] },
  });
  fireEvent.click(screen.getByRole("button", { name: "Validate & Continue" }));
  await screen.findByRole("alert");
  expect(screen.getByLabelText("Dataset name")).toHaveValue(
    "Private seasonal source",
  );
  expect(screen.getByText("retail.csv")).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Validate & Continue" }),
  ).toBeEnabled();
});
it("rejects empty and unsupported file selections without sending them", async () => {
  renderUpload();
  await screen.findByText(/Maximum 50 MiB/);
  const input = screen.getByLabelText("Transaction file");
  fireEvent.change(input, { target: { files: [new File([], "empty.csv")] } });
  expect(screen.getByRole("alert")).toHaveTextContent("empty");
  fireEvent.change(input, {
    target: { files: [new File(["bad"], "macro.xlsm")] },
  });
  expect(screen.getByRole("alert")).toHaveTextContent("CSV or XLSX");
  expect(api.post).not.toHaveBeenCalled();
});
it("stops polling immediately when the backend reports a terminal failure", async () => {
  api.post.mockImplementation((path) =>
    path.endsWith("preview")
      ? Promise.resolve({
          data: {
            columns: ["InvoiceNo", "StockCode", "Quantity"],
            sample: [["1", "A", "1"]],
            mapping: {
              InvoiceNo: "InvoiceNo",
              StockCode: "StockCode",
              Quantity: "Quantity",
            },
          },
        })
      : Promise.resolve({ data: { dataset_id: "failed-job", processing_status: "Processing" } }),
  );
  api.get.mockImplementation((path) =>
    path.includes("upload-config")
      ? Promise.resolve({ data: { max_bytes: 52428800 } })
      : Promise.resolve({
          data: {
            processing_status: "Failed",
            processing_stage: "Failed",
            processing_error: "FileNotFoundError during parsing: source is unavailable",
          },
        }),
  );
  renderUpload();
  await screen.findByText(/Maximum 50 MiB/);
  fireEvent.change(screen.getByLabelText("Transaction file"), {
    target: { files: [new File(["InvoiceNo,StockCode,Quantity\n1,A,1"], "input.csv")] },
  });
  fireEvent.click(screen.getByRole("button", { name: "Validate & Continue" }));
  await screen.findByText("Preview and map columns");
  fireEvent.click(screen.getByRole("button", { name: "Upload & Process" }));
  await waitFor(() =>
    expect(screen.getByRole("alert")).toHaveTextContent("source is unavailable"),
  );
  expect(screen.queryByText("Reconnecting to processing job…")).not.toBeInTheDocument();
  expect(api.get).toHaveBeenCalledTimes(2);
});
