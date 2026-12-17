import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'
import { IconLots } from '@/components/BrandIcons'

export const IntradayT = lazy(() => import('./Page').then(m => ({ default: m.IntradayT })))

const extension: FrontendExtension = {
  id: 'official.intraday-t',
  apiVersion: 1,
  routes: [
    { id: 'intraday-t', path: '/intraday-t', component: IntradayT },
  ],
  navigation: [
    { id: 'intraday-t', routeId: 'intraday-t', label: '做T增强', icon: IconLots },
  ],
}

export default extension
