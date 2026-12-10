/**
 * ECharts 按需注册（全站唯一入口）
 *
 * 2026-12-10：原先 4 个页面 `import * as echarts from 'echarts'`（全量包）会被
 * Rollup 合并成公共 chunk（实测 install-*.js ≈ 536 KB / gzip 180 KB），而聊天页
 * 通过 Rich Block 注册表静态引入 ChartBlock，使**聊天首屏也下载整包图表库**。
 * 这里统一改为 `echarts/core` + 显式注册实际用到的图表/组件/渲染器：
 *   - 折线 / 柱状 / 饼 / 关系图 / 雷达 / 仪表盘
 *   - 标题 / 提示 / 网格 / 图例 / 雷达坐标
 * 新增图表类型时只改这一个文件，避免再次出现「某个页面偷偷拉全量包」。
 */
import * as echarts from 'echarts/core'
import {
  BarChart,
  GaugeChart,
  GraphChart,
  LineChart,
  PieChart,
  RadarChart,
} from 'echarts/charts'
import {
  GridComponent,
  LegendComponent,
  RadarComponent,
  TitleComponent,
  TooltipComponent,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

echarts.use([
  BarChart,
  GaugeChart,
  GraphChart,
  LineChart,
  PieChart,
  RadarChart,
  GridComponent,
  LegendComponent,
  RadarComponent,
  TitleComponent,
  TooltipComponent,
  CanvasRenderer,
])

export default echarts
