import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'
import { IconPaper } from '@/components/BrandIcons'

export const Xueqiu = lazy(() => import('./Page').then(m => ({ default: m.Xueqiu })))

const extension: FrontendExtension = {
  id: 'official.xueqiu-follow',
  apiVersion: 1,
  routes: [
    { id: 'xueqiu-follow', path: '/xueqiu-follow', component: Xueqiu },
  ],
  navigation: [
    { id: 'xueqiu-follow', routeId: 'xueqiu-follow', label: '雪球跟单', icon: IconPaper },
  ],
}

export default extension
