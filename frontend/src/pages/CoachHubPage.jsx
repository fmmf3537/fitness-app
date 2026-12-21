import { Navigate, useSearchParams } from 'react-router-dom'
import PageHeader from '../components/PageHeader'
import CoachChatPage from './CoachChatPage'

/**
 * 教练页只承载聊天。教练须知是低频配置，放到设置里。
 * 旧链接 /coach?tab=prefs 转到独立须知页。
 */
export default function CoachHubPage() {
  const [searchParams] = useSearchParams()
  if (searchParams.get('tab') === 'prefs') {
    return <Navigate to="/coach-preferences" replace />
  }

  return (
    <div data-testid="coach-hub" className="flex min-h-[calc(100dvh-10.5rem)] flex-col md:min-h-0">
      <PageHeader title="教练" subtitle="和你的 AI 教练聊聊" />
      <div className="min-h-0 flex-1">
        <CoachChatPage embedded />
      </div>
    </div>
  )
}
