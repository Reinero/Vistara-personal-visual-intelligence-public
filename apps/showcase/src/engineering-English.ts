import type { cases } from "./data";

type CaseStudy = (typeof cases)[number];
type Copy = Pick<
  CaseStudy,
  "title" | "problem" | "decision" | "conditions" | "checks" | "limits"
>;
const copy: Partial<Record<string, Copy>> = {
  "people-gpu": {
    title: "GPU-accelerated face scanning",
    problem:
      "How can face scanning get faster while preserving detection results and the ability to resume?",
    decision:
      "Move detection and feature extraction to CUDA and keep the clustering path unchanged. Measure steady-state throughput separately from batch time including process startup.",
    conditions:
      "PVI 0.2.17 · Windows 11 · RTX 5080 (16 GiB) · CUDA 12 with TF32 disabled. ONNX Runtime: CPU 1.31.0, GPU 1.23.2. The fixed sample covered 64 evenly selected images with 85 faces. Each device ran three alternating trials with a new process, empty detection staging, and warmed drivers and file cache.",
    checks:
      "Face IDs and bounding boxes matched across all six runs. The minimum feature-vector cosine similarity was 0.99999976. With the GPU hidden, all four test images ran on CPU. In a mixed resume test, one CPU detection receipt was reused and the GPU processed the remaining three images.",
    limits:
      "The benchmark covers detection and feature extraction. Runtime versions differ, and a separate 79.39-second cold start under a concurrent probe was excluded. These results cannot be extrapolated to whole-library scanning, clustering, or end-to-end performance. Per-image timestamps were unavailable, so the throughput medians come from the report.",
  },
  "png-cache": {
    title: "Large-image conversion",
    problem: "Why do some large PNG conversions take much longer than others?",
    decision:
      "Check whether ImageMagick spills its pixel cache to disk, then adjust the heap budget per conversion where resources allow. Keep the existing path when memory is tight.",
    conditions: "Focus on pre-tagging image conversion and temporary I/O.",
    checks:
      "Compare dimensions, color mode, decoded pixels, and encoded output to check that resource tuning preserves the input.",
    limits:
      "Historical records support the diagnosis and engineering decision. Per-image results were not archived, so this case contains no performance figures.",
  },
  "preview-encoding": {
    title: "Browsing during scans",
    problem: "How can fit-to-screen previews avoid unnecessary encoding work?",
    decision:
      "Compare the size of JPEG and PNG candidates before choosing a faster WebP search. Keep the exhaustive search when sizes are close and separate the cache recipes.",
    conditions:
      "Repeat browsing, filtering, and opening details while a scan runs.",
    checks:
      "Compare encoded bytes and decoded pixels on identical input and record tail browsing latency.",
    limits:
      "Historical records support the decision. Per-operation measurements were not archived, so this case contains no performance figures.",
  },
  "prediction-jobs": {
    title: "Dual-model tagging jobs",
    problem:
      "Why does a dual-model backfill restart prediction workers so often?",
    decision:
      "Let an explicit GPU recipe handle more missing prediction pairs per job. Keep inference and commits per image, and preserve the conservative CPU dispatch limit.",
    conditions:
      "Hold models, input order, and execution recipe constant in an isolated ledger.",
    checks:
      "Compare input evidence, effective tags, and conflicts. Check application results separately from bitwise agreement of floating-point scores.",
    limits:
      "Historical records support the scheduling decision. The original prediction ledger was not archived, so this case contains no performance figures.",
  },
};
const gpuMetrics = [
  {
    label: "Steady-state throughput",
    unit: "images/min",
    note: "Median over three runs using 63 completion intervals from the first to the last image. Higher is better.",
  },
  {
    label: "Batch time",
    unit: "s",
    note: "From interpreter start to the last detection receipt. CPU: 15.07 / 17.15 / 15.27 s. GPU: 12.29 / 11.50 / 11.88 s. Median of three trials. Lower is better.",
  },
];

export function englishCase(caseStudy: CaseStudy): CaseStudy {
  return {
    ...caseStudy,
    ...copy[caseStudy.id],
    metrics:
      caseStudy.id === "people-gpu"
        ? caseStudy.metrics.map((metric, i) => ({
            ...metric,
            ...gpuMetrics[i],
          }))
        : caseStudy.metrics,
  };
}
