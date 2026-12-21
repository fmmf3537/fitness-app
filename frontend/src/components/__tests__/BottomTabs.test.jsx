import { render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import BottomTabs from '../BottomTabs'
import { CandidateQueueContext } from '../useCandidateQueue'
import { installMatchMedia } from '../../test/mockMatchMedia'

function renderTabs(initialPath = '/', pendingCount = 0) {
  return render(
    <CandidateQueueContext.Provider value={{ candidates: [], pendingCount, error: '', loading: false }}>
      <MemoryRouter initialEntries={[initialPath]}>
        <BottomTabs />
      </MemoryRouter>
    </CandidateQueueContext.Provider>,
  )
}

describe('BottomTabs 移动端底部 Tab 栏', () => {
  beforeEach(() => {
    installMatchMedia(true)
  })

  afterEach(() => {
    installMatchMedia(false)
  })

  it('渲染五个 Tab 及正确 href，每个 Tab 含图标', () => {
    renderTabs()
    const nav = screen.getByTestId('bottom-tabs')
    const tabs = [
      ['日历', '/'],
      ['计划', '/plans'],
      ['趋势', '/trends'],
      ['教练', '/coach'],
      ['设置', '/settings'],
    ]
    for (const [name, href] of tabs) {
      const link = within(nav).getByRole('link', { name })
      expect(link).toHaveAttribute('href', href)
      expect(link.querySelector('svg')).not.toBeNull()
    }
  })

  it('激活态 text-brand-700，未激活 text-ink-600', () => {
    renderTabs('/trends')
    const nav = screen.getByTestId('bottom-tabs')
    expect(within(nav).getByRole('link', { name: '趋势' })).toHaveClass('text-brand-700')
    expect(within(nav).getByRole('link', { name: '日历' })).toHaveClass('text-ink-600')
    expect(within(nav).getByRole('link', { name: '设置' })).toHaveClass('text-ink-600')
  })

  it('根路由 / 精确匹配激活（/workouts 不激活日历）', () => {
    renderTabs('/workouts')
    const nav = screen.getByTestId('bottom-tabs')
    expect(within(nav).getByRole('link', { name: '日历' })).toHaveClass('text-ink-600')
  })

  it('fixed 底部定位 + 底部安全区 padding class', () => {
    renderTabs()
    const nav = screen.getByTestId('bottom-tabs')
    expect(nav.className).toContain('fixed')
    expect(nav.className).toContain('bottom-0')
    expect(nav.className).toContain('pb-[env(safe-area-inset-bottom)]')
  })

  it('桌面断点（≥md）不渲染', () => {
    installMatchMedia(false)
    renderTabs()
    expect(screen.queryByTestId('bottom-tabs')).not.toBeInTheDocument()
  })

  it('有待确认时底栏日历显示徽章，并可一点进入队列', () => {
    renderTabs('/', 2)
    const badge = screen.getByTestId('bottom-pending-badge')
    expect(badge).toHaveTextContent('2')
    expect(badge).toHaveAttribute('href', '/candidates')
  })

  it('没有待确认时不显示底栏徽章', () => {
    renderTabs('/', 0)
    expect(screen.queryByTestId('bottom-pending-badge')).not.toBeInTheDocument()
  })
})
