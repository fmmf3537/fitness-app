import { render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import CoachHubPage from '../CoachHubPage'

vi.mock('../CoachChatPage', () => ({
  default: function MockCoachChatPage() {
    return <div data-testid="coach-chat">chat</div>
  },
}))

describe('CoachHubPage', () => {
  it('默认只渲染聊天，不再并排教练须知', () => {
    render(
      <MemoryRouter initialEntries={['/coach']}>
        <Routes>
          <Route path="/coach" element={<CoachHubPage />} />
        </Routes>
      </MemoryRouter>,
    )
    expect(screen.getByTestId('coach-hub')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: '教练' })).toBeInTheDocument()
    expect(screen.getByTestId('coach-chat')).toBeInTheDocument()
    expect(screen.queryByRole('tab', { name: '教练须知' })).not.toBeInTheDocument()
    expect(screen.queryByText('教练须知')).not.toBeInTheDocument()
  })

  it('旧链接 /coach?tab=prefs 转到独立须知页', () => {
    render(
      <MemoryRouter initialEntries={['/coach?tab=prefs']}>
        <Routes>
          <Route path="/coach" element={<CoachHubPage />} />
          <Route path="/coach-preferences" element={<div data-testid="prefs-page">prefs</div>} />
        </Routes>
      </MemoryRouter>,
    )
    expect(screen.getByTestId('prefs-page')).toBeInTheDocument()
    expect(screen.queryByTestId('coach-hub')).not.toBeInTheDocument()
  })
})
