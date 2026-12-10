/**
 * Rich Block 组件注册表
 *
 * 新增 type 只需：1) import 组件 2) 加到 REGISTRY
 */

import { defineAsyncComponent, type Component } from 'vue'
import MeetingCard from './MeetingCard.vue'
import TaskListBlock from './TaskListBlock.vue'
import KnowledgeRefBlock from './KnowledgeRefBlock.vue'
import MemberCardBlock from './MemberCardBlock.vue'
import FormulaBlock from './FormulaBlock.vue'
import HypothesisBlock from './HypothesisBlock.vue'
import ProjectSummaryBlock from './ProjectSummaryBlock.vue'
import TranscriptBlock from './TranscriptBlock.vue'
import TableBlock from './TableBlock.vue' // PR #3 新增

// 2026-12-10: 图表块改为异步加载 —— echarts 按需包只在真的出现图表时下载，
// 不再随聊天首屏静态加载（原实测 install-*.js ≈ 536 KB 被 ChatViewSSE 静态拉取）。
const ChartBlock = defineAsyncComponent(() => import('./ChartBlock.vue'))
import FallbackBlock from './FallbackBlock.vue'

const REGISTRY: Record<string, Component> = {
  meeting: MeetingCard,
  task_list: TaskListBlock,
  knowledge_ref: KnowledgeRefBlock,
  member: MemberCardBlock,
  formula: FormulaBlock,
  hypothesis: HypothesisBlock,
  project: ProjectSummaryBlock,
  transcript: TranscriptBlock,
  chart: ChartBlock,
  table: TableBlock, // PR #3 新增
  fallback: FallbackBlock
}

export function resolveBlock(type: string): Component {
  return REGISTRY[type] || REGISTRY.fallback
}

export function registerBlock(type: string, component: Component) {
  REGISTRY[type] = component
}
