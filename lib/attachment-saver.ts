// lib/attachment-saver.ts —— 截图落库用的宿主服务面（从 browser-tools 拆出）。
//
// 为什么单列：tools 的 ToolDeps 需要这个类型，而 browser-tools 又要从 tools 取
// messagesOf / toolTimeoutOf。类型定义留在 browser-tools 会形成三方模块环；放在这枚
// 仅含类型的零依赖模块里，两边都只指向它。browser-tools 仍 re-export 这个名字。

/** 截图落库用的宿主 attachment 服务；没有时截图工具不注册。 */
export interface AttachmentSaver {
  saveImage: (input: {
    data: Uint8Array;
    mediaType: "image/png" | "image/jpeg";
    name?: string;
  }) => Promise<Record<string, unknown>>;
}
