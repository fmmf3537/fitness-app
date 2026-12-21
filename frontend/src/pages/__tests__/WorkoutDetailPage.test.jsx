import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import WorkoutDetailPage from '../WorkoutDetailPage'

vi.mock('echarts', () => ({
  init: vi.fn(() => ({
    setOption: vi.fn(),
    resize: vi.fn(),
    dispose: vi.fn(),
  })),
}))

function mockResponse(data, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: async () => data }
}

const WORKOUT = {
  id: 1,
  date: '2026-08-03',
  title: '胸部训练',
  match_status: 'auto_matched',
  tags: 'strength_training',
  duration_s: 3600,
  calories: 350,
  avg_hr: 120,
  max_hr: 158,
  movements: [
    {
      name: '卧推',
      sets: [{ weight: 60, unit: 'kg', reps: 10, time: 0, done: true, rpe: 8 }],
    },
  ],
  heart_rate: [
    { t: 1754, hr: 118 },
    { t: 1755, hr: 122 },
  ],
  xunji_raw: {
    source: 'xunji',
    title: '胸部训练',
    datestr: '2026-08-03',
    note: '状态不错',
    localid: 'x1',
    start: 1754186400000,
    end: 1754190000000,
    movements: [
      {
        name: '卧推',
        sets: [{ weight: 60, unit: 'kg', reps: 10, done: true }],
      },
    ],
    foo: 'bar',
  },
  garmin_raw: {
    source: 'garmin',
    activity_id: 'g1',
    summary: {
      activityId: 'g1',
      activityName: '力量训练',
      activityType: { typeKey: 'strength_training' },
      startTimeLocal: '2026-08-03 18:00:00',
      duration: 3600,
      calories: 350,
      averageHR: 120,
      maxHR: 158,
      distance: 0,
    },
  },
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/workouts/1']}>
      <Routes>
        <Route path="/workouts/:id" element={<WorkoutDetailPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('WorkoutDetailPage', () => {
  beforeEach(() => {
    localStorage.setItem('fh_token', 'test-token')
    globalThis.fetch = vi.fn(() => Promise.resolve(mockResponse(WORKOUT)))
  })

  it('渲染摘要数据', async () => {
    renderPage()
    expect(await screen.findByText('胸部训练')).toBeInTheDocument()
    expect(screen.getByTestId('workout-detail-header')).toHaveTextContent('胸部训练')
    expect(screen.getByRole('button', { name: '返回' })).toBeInTheDocument()
    expect(screen.queryByText('← 返回日历')).not.toBeInTheDocument()
    expect(screen.getByText('1 小时')).toBeInTheDocument()
    expect(screen.getByText('350 千卡')).toBeInTheDocument()
    expect(screen.getByText('120 bpm')).toBeInTheDocument()
    expect(screen.getByText('158 bpm')).toBeInTheDocument()
    expect(screen.getByTestId('summary-card')).toBeInTheDocument()
    expect(globalThis.fetch).toHaveBeenCalledWith(
      '/api/workouts/1',
      expect.objectContaining({
        headers: expect.objectContaining({ Authorization: 'Bearer test-token' }),
      }),
    )
  })

  it('融合标签页显示组次和心率图', async () => {
    renderPage()
    expect(await screen.findByText('卧推')).toBeInTheDocument()
    expect(screen.getByText(/60\s*kg\s*×\s*10/)).toBeInTheDocument()
    expect(screen.getByText(/RPE 8/)).toBeInTheDocument()
    expect(screen.getByText(/已完成/)).toBeInTheDocument()
    expect(screen.getByTestId('set-row')).toBeInTheDocument()
    expect(screen.getByTestId('hr-chart')).toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })

  it('切换到训记原始 / 佳明原始标签', async () => {
    const user = userEvent.setup()
    renderPage()
    await screen.findByText('卧推')

    await user.click(screen.getByRole('tab', { name: '训记原始' }))
    const xunji = screen.getByTestId('xunji-raw')
    expect(xunji).toHaveTextContent('胸部训练')
    expect(xunji).toHaveTextContent('2026-08-03')
    expect(xunji).toHaveTextContent('状态不错')
    expect(xunji).toHaveTextContent('bar')
    expect(xunji.textContent).toContain('"foo"')
    expect(screen.queryByTestId('hr-chart')).not.toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: '佳明原始' }))
    const garmin = screen.getByTestId('garmin-raw')
    expect(garmin).toHaveTextContent('力量训练')
    expect(garmin).toHaveTextContent('力量训练')
    expect(garmin).toHaveTextContent('g1')
    expect(garmin.textContent).toContain('"g1"')

    await user.click(screen.getByRole('tab', { name: '融合' }))
    expect(screen.getByText('卧推')).toBeInTheDocument()
  })

  it('无心率数据时显示提示', async () => {
    globalThis.fetch = vi.fn(() =>
      Promise.resolve(mockResponse({ ...WORKOUT, heart_rate: null })),
    )
    renderPage()
    expect(await screen.findByText('无心率数据')).toBeInTheDocument()
  })

  describe('逐组心率列（V4-8）', () => {
    it('有 set_hr 数据时显示心率列', async () => {
      globalThis.fetch = vi.fn(() =>
        Promise.resolve(
          mockResponse({
            ...WORKOUT,
            set_hr: [
              {
                movement_name: '卧推',
                set_index: 1,
                hr_avg: 102,
                hr_max: 104,
                hr_min: 100,
                hr_recovery_30s: 88,
                confidence: 'high',
              },
            ],
          }),
        ),
      )
      renderPage()
      expect(await screen.findByText('心率 均/峰/恢复')).toBeInTheDocument()
      expect(screen.getByText('102/104/88')).toBeInTheDocument()
    })

    it('低置信度行加 ~ 前缀', async () => {
      globalThis.fetch = vi.fn(() =>
        Promise.resolve(
          mockResponse({
            ...WORKOUT,
            set_hr: [
              {
                movement_name: '卧推',
                set_index: 1,
                hr_avg: 102,
                hr_max: 104,
                hr_min: 100,
                hr_recovery_30s: 88,
                confidence: 'low',
              },
            ],
          }),
        ),
      )
      renderPage()
      expect(await screen.findByText('~102/104/88')).toBeInTheDocument()
    })

    it('hr_recovery_30s 为 null 时该槽位降级为 -', async () => {
      globalThis.fetch = vi.fn(() =>
        Promise.resolve(
          mockResponse({
            ...WORKOUT,
            set_hr: [
              {
                movement_name: '卧推',
                set_index: 1,
                hr_avg: 102,
                hr_max: 104,
                hr_min: 100,
                hr_recovery_30s: null,
                confidence: 'high',
              },
            ],
          }),
        ),
      )
      renderPage()
      expect(await screen.findByText('102/104/-')).toBeInTheDocument()
    })

    it('workout 无 set_hr 字段时整列不显示', async () => {
      renderPage()
      await screen.findByText('卧推')
      expect(screen.queryByText('心率 均/峰/恢复')).toBeNull()
      expect(screen.queryAllByTestId('set-hr-cell')).toHaveLength(0)
    })

    it('set_hr 为空数组时同 undefined，整列不显示', async () => {
      globalThis.fetch = vi.fn(() =>
        Promise.resolve(mockResponse({ ...WORKOUT, set_hr: [] })),
      )
      renderPage()
      await screen.findByText('卧推')
      expect(screen.queryByText('心率 均/峰/恢复')).toBeNull()
      expect(screen.queryAllByTestId('set-hr-cell')).toHaveLength(0)
    })

    it('多组部分匹配：未匹配组显示 -，匹配组显示数值', async () => {
      globalThis.fetch = vi.fn(() =>
        Promise.resolve(
          mockResponse({
            ...WORKOUT,
            movements: [
              {
                name: '卧推',
                sets: [
                  { weight: 60, unit: 'kg', reps: 10, time: 0, done: true, rpe: 8 },
                  { weight: 60, unit: 'kg', reps: 8, time: 0, done: true, rpe: 9 },
                ],
              },
            ],
            set_hr: [
              {
                movement_name: '卧推',
                set_index: 2,
                hr_avg: 130,
                hr_max: 140,
                hr_min: 125,
                hr_recovery_30s: 110,
                confidence: 'high',
              },
            ],
          }),
        ),
      )
      renderPage()
      await screen.findByText('卧推')
      const cells = screen.getAllByTestId('set-hr-cell')
      expect(cells).toHaveLength(2)
      expect(cells[0]).toHaveTextContent('-')
      expect(cells[1]).toHaveTextContent('130/140/110')
    })
  })

  describe('删除训练（V3-11）', () => {
    function renderWithHome() {
      return render(
        <MemoryRouter initialEntries={['/workouts/1']}>
          <Routes>
            <Route path="/workouts/:id" element={<WorkoutDetailPage />} />
            <Route path="/" element={<div>日历首页</div>} />
          </Routes>
        </MemoryRouter>,
      )
    }

    it('确认删除后调用 DELETE 并返回日历', async () => {
      const user = userEvent.setup()
      globalThis.fetch = vi.fn((url, options = {}) => {
        if (options.method === 'DELETE') {
          return Promise.resolve(mockResponse({ ok: true, id: 1 }))
        }
        return Promise.resolve(mockResponse(WORKOUT))
      })
      renderWithHome()
      await screen.findByText('胸部训练')

      await user.click(screen.getByTestId('delete-workout'))

      // ConfirmDialog：文案写明 AI 点评一并删除、可在“已删除”里恢复
      const dialog = screen.getByTestId('confirm-dialog')
      expect(dialog).toHaveTextContent('确定删除这次训练吗？')
      expect(dialog).toHaveTextContent('AI 点评')
      expect(dialog).toHaveTextContent('恢复')
      await user.click(screen.getByTestId('confirm-dialog-confirm'))

      await screen.findByText('日历首页')
      expect(globalThis.fetch).toHaveBeenCalledWith(
        '/api/workouts/1',
        expect.objectContaining({ method: 'DELETE' }),
      )
    })

    it('取消确认则不发送 DELETE，停留在详情页', async () => {
      const user = userEvent.setup()
      renderWithHome()
      await screen.findByText('胸部训练')

      await user.click(screen.getByTestId('delete-workout'))
      await user.click(screen.getByTestId('confirm-dialog-cancel'))

      expect(globalThis.fetch).not.toHaveBeenCalledWith(
        '/api/workouts/1',
        expect.objectContaining({ method: 'DELETE' }),
      )
      expect(screen.getByText('胸部训练')).toBeInTheDocument()
      expect(screen.queryByTestId('confirm-dialog')).not.toBeInTheDocument()
    })
  })
})
