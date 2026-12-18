import Schema from "schemastery";
import { ToolDefinition } from "@deepseek-ai/dsh-tools";
//#region src/context.d.ts
/**
 * 0.2.0 起 dsh-llm 的 MessageSourceMap 为 merge-extensible sum type
 * （每个生产者声明自己的 kind，不再有共享的 catch-all "plugin" 值；声明手法
 * 对齐官方 dsh-tools/dsh-user-approval 等内部包的 module augmentation）。
 * 本插件在此声明自己的消息来源 kind：dsh-sgme。
 */
declare module '@deepseek-ai/dsh-llm' {
  interface MessageSourceMap {
    'dsh-sgme': {
      kind: 'dsh-sgme';
    };
  }
}
/** 注入 profile（I1/I2/I3 层组合；D21-31 起不再对应 templates mode）。 */
type InjectMode = 'i1' | 'i2' | 'i3' | 'i1i2' | 'i1i3' | 'i2i3' | 'i1i2i3';
//#endregion
//#region src/commands.d.ts
/** dsh 命令结果（对齐 dsh-commands CommandResult）。 */
type CommandResult = {
  kind: 'success';
  text: string;
} | {
  kind: 'error';
  text: string;
};
/** dsh 命令 invocation（执行上下文）。 */
interface CommandInvocation {
  readonly rawInput: string;
  readonly signal: AbortSignal;
}
//#endregion
//#region src/index.d.ts
declare const name = "dsh-sgme";
declare const inject: string[];
type Cleanup = () => void;
interface HostCommands {
  register: (definition: {
    name: string;
    description: string;
    handler: (invocation: CommandInvocation) => Promise<CommandResult>;
  }) => () => void;
}
interface HostSystemPrompt {
  section: (section: {
    name: string;
    order: number;
    text: string | ((context: Record<string, unknown>) => string);
  }) => () => void;
}
interface CordisContext {
  logger: (name: string) => {
    info: (msg: string) => void;
    warn: (msg: string) => void;
  };
  effect: (fn: () => void | Cleanup | Promise<void | Cleanup>, label?: string) => unknown;
  on: (event: string, handler: (...args: any[]) => any) => () => void;
  inject?: (services: string[], callback: (scope: CordisContext) => void) => unknown;
  systemPrompt?: HostSystemPrompt;
  tools?: {
    register: (tool: ToolDefinition) => () => void;
  };
  commands?: HostCommands;
}
/** 插件配置（由 cordis.yml 的 config 注入，install.py 写入 .env 后 dsh 加载）。 */
interface Config {
  baseUrl: string;
  agentKey: string;
  adminKey: string;
  agentId: string;
  injectMode: InjectMode;
  roleInject?: boolean;
  injectMaxTokens: number;
  searchLimit: number;
  projectHint?: string;
  rulesPath?: string;
  syncOnTurnEnd: boolean;
  turnBatchSize: number;
  evolveEnabled?: boolean;
  evolveMinRounds?: number;
  eventSubscribe?: boolean;
  eventNotifyTypes?: string[];
}
declare const Config: Schema<Config>;
/**
 * 插件入口（Cordis apply）。
 *
 * 拼装 5 类能力：
 * 1. sgmeClient — HTTP 客户端（其他能力共享）
 * 2. tools — memory_search + wiki_search 工具注册（核心，必需）
 * 3. context — 画像首步注入（agent/pre-step 拦截）
 * 4. commands — /sgme 综合检索命令（可选子作用域）
 * 5. systemPrompt + sessionSync — 规则/协议 section 与会话入库
 *
 * T-526 故障隔离：契约自检按面独立降级；SGME 调用失败只 log，绝不阻塞 dsh 主循环。
 */
declare function apply(ctx: CordisContext, config: Config): void;
//#endregion
export { Config, apply, inject, name };