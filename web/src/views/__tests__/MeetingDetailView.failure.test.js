/**
 * 桌面端会议详情 —— 失败态 UI 回归测试 (2026-10-25)
 *
 * 背景: 会议 258 失败后, 桌面详情页只有一枚「处理失败」徽标 ——
 * 用户看不到原因。
 *
 * ⚠️ 2026-12-01 契约变更（主指挥拍板）：
 *   **一个会议结束就是结束了** —— 失败也是终态。
 *   失败卡片只保留「可读原因 + 技术详情」，不再提供任何补救入口：
 *     ❌ 重新处理（reprocess）
 *     ❌ 补传录音到本会议
 *     ❌ 重新录制
 *   理由：这些入口会让用户在一个已结束的会议基础上继续操作/续录，
 *   存在「从旧会议错误录制」的风险。
 *
 * 本测试 mount **真实视图** (shallowMount, 子组件 stub 掉), 覆盖:
 * ① status=error + 无音频 ⇒ 失败卡片 + 可读标题，且没有任何操作按钮
 * ② status=error + 有音频 ⇒ 同样只有可读原因，不调 reprocess
 * ③ status=completed ⇒ 不渲染失败卡片 (不误伤正常会议)
 */
import { shallowMount, flushPromises } from '@vue/test-utils'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { nextTick } from 'vue'
import MeetingDetailView from '../MeetingDetailView.vue'

const axiosMock = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
  patch: vi.fn(),
}))
const routerPush = vi.hoisted(() => vi.fn())

vi.mock('axios', () => ({ default: axiosMock }))
vi.mock('vue-router', () => ({
  useRoute: () => ({ params: { id: '259' }, query: {}, push: routerPush }),
  useRouter: () => ({ push: routerPush, replace: vi.fn(), back: vi.fn() }),
}))
vi.mock('@/stores/member', () => ({
  useMemberStore: () => ({ fetchMembers: vi.fn(), members: [], memberInfo: {} }),
}))

const REASON_258 =
  '录音超过 30min 未 stop, (last_chunk_index=-1, total_chunks=None), ' +
  '[UA: Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 ' +
  '(KHTML, like Gecko) Version/26.6 Mobile/15E148 Safari/604.1]'

const MEETING_NO_AUDIO = {
  id: 259,
  title: '正在听会（ID 259）',
  status: 'error',
  error_reason: REASON_258,
  audio_url: null,
  last_chunk_index: -1,
  transcript: [],
  transcript_polished: [],
  speaker_stats: [],
  start_time: '2026-10-19T13:00:00',
  location: '三问园',
}

const MEETING_WITH_AUDIO = {
  ...MEETING_NO_AUDIO,
  id: 260,
  status: 'error',
  error_reason: 'merge failed: ffmpeg exited 1',
  audio_url: 'recordings/260/merged.m4a',
  last_chunk_index: 2,
}

const MEETING_OK = { ...MEETING_NO_AUDIO, id: 261, status: 'completed', error_reason: null }

async function mountView(meeting) {
  axiosMock.get.mockImplementation((url) => {
    if (String(url).includes('/meetings/259') || String(url).includes('/meetings/260') || String(url).includes('/meetings/261')) {
      return Promise.resolve({ data: meeting })
    }
    return Promise.resolve({ data: {} })
  })
  const wrapper = shallowMount(MeetingDetailView, {
    global: {
      stubs: {
        'el-icon': { template: '<i><slot /></i>' },
      },
    },
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

describe('MeetingDetailView 失败态 UI（终态，无补救入口）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('① status=error + 无音频 ⇒ 失败卡片 + 可读标题，无任何操作按钮', async () => {
    const wrapper = await mountView(MEETING_NO_AUDIO)

    const card = wrapper.find('.failure-banner')
    expect(card.exists()).toBe(true)
    expect(wrapper.find('.failure-title').text()).toBe('录音没有正常结束')

    // 不得把裸技术串当主文案
    const detail = wrapper.find('.failure-detail').text()
    expect(detail).not.toContain('last_chunk_index')
    expect(detail).not.toContain('未 stop')

    // 2026-12-01: 终态会议不给任何补救入口
    expect(wrapper.find('.failure-actions').exists()).toBe(false)
    const text = card.text()
    expect(text).not.toContain('补传录音')
    expect(text).not.toContain('重新录制')
    expect(text).not.toContain('重新处理')

    wrapper.unmount()
  })

  it('② status=error + 有音频 ⇒ 只有可读原因，不调 reprocess', async () => {
    const wrapper = await mountView(MEETING_WITH_AUDIO)

    expect(wrapper.find('.failure-banner').exists()).toBe(true)
    expect(wrapper.find('.failure-title').text()).toBe('音频合并失败')
    expect(wrapper.find('.failure-actions').exists()).toBe(false)
    expect(axiosMock.post).not.toHaveBeenCalled()

    wrapper.unmount()
  })

  it('③ status=completed ⇒ 不渲染失败卡片', async () => {
    const wrapper = await mountView(MEETING_OK)
    expect(wrapper.find('.failure-banner').exists()).toBe(false)
    wrapper.unmount()
  })
})