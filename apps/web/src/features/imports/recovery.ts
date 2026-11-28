// Advice explains existing actions; it never grants permission to retry or change sources.
const advice: Record<string, string> = {
  ROOT_RELOCATED_REPREPARE:
    "图库根路径已重新登记。请按新位置重新预检并确认范围；旧批次保留历史，不会自动沿用旧路径继续扫描。",
  SOURCE_CONTEXT_STALE:
    "来源已变化。核对来源后，显式选择“使用当前来源处理本批成功图片”；不会自动换源。",
  SOURCE_SCOPE_UNAVAILABLE:
    "来源当前不可用。到来源管理核对配置，再刷新本批状态。",
  CAPABILITY_DISABLED:
    "相关模块已关闭。到设置核对配置，启用后刷新；本页不会自动启用模块。",
  PREDICTOR_UNAVAILABLE:
    "模型计算暂不可用。核对模型和运行依赖后刷新，再重试本批未完成项。",
  MODEL_RUNTIME_MISMATCH:
    "模型运行环境与登记配方不一致。修复环境后重试，不用其他配方替代。",
  MODEL_ARTIFACT_INVALID:
    "模型文件或校验不符合登记信息。恢复已登记的模型文件后重试。",
  PREDICTION_INPUT_CHANGED:
    "原文件内容已变化。重新预检并确认新版本，不对本批旧内容身份强行重试。",
  FILE_CHANGED_SINCE_PREVIEW:
    "文件版本已变化。重新预检并确认新版本，原批次保留历史。",
  ASSET_NOT_AVAILABLE:
    "图片当前不可读。检查原目录、权限和图片可用状态，再刷新。",
  PATH_UNREADABLE: "原路径不可读。检查目录连接和读取权限，再重试未完成项。",
  ROOT_POLICY_VIOLATION:
    "原目录身份或安全边界已变化。核对图库目录，重新预检；不要直接沿用旧清单。",
  DISK_FULL:
    "可用磁盘空间不足。释放应用数据目录所在磁盘的空间后，重试未完成项。",
  FILE_TOO_LARGE:
    "文件超过支持上限。缩小导入范围或排除此文件；重试不会放宽上限。",
  IMAGE_TOO_LARGE:
    "图片像素超过支持上限。缩小导入范围或排除此文件；本页不会修改原图。",
  PREDICTION_INPUT_UNSUPPORTED:
    "图片不符合该模型的输入范围。核对格式和尺寸，重试不会改变模型配方。",
  UNSUPPORTED_FORMAT:
    "当前格式不受支持。排除此文件后重新预检，不会静默转换原图。",
  IMAGE_DECODE_FAILED:
    "图片无法解码。检查文件是否损坏；若更换了内容，需要重新预检。",
  PROTECTED_EVALUATION_ASSET: "图片受评测身份保护，本批不会绕过保护进行打标。",
  PROTECTION_UNAVAILABLE:
    "图片保护状态暂不能核验。恢复相关状态后再重试，不跳过身份检查。",
  TAG_ITEMS_FAILED:
    "部分图片处理失败。展开该来源的失败项查看原因；重试仅恢复未完成项，已成功项保留。",
  TAG_ITEMS_INCOMPLETE:
    "模型处理尚未完整覆盖本批图片。查看来源失败项和排除原因，再按本批可用操作恢复；成功项保留。",
  PUBLICATION_FAILED:
    "检索发布失败，已完成的模型输出保留。查看来源状态并修复原因后重试本批未完成项；成功的模型计算不重跑。",
  AUTO_PROCESS_CONFLICT:
    "自动处理新图与固定批次互斥。到新图处理设置显式关闭后再操作。",
};

export function recoveryAdvice(code: string | null | undefined): string {
  return code
    ? advice[code] ||
        "保留此错误码并检查批次诊断；按当前可用操作恢复，不要新建重复任务。"
    : "";
}
