import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'
import { IconLeader } from '@/components/BrandIcons'

export const ConceptLeader = lazy(() => import('./Page').then(m => ({ default: m.ConceptLeader })))

const extension: FrontendExtension = {
  id: 'official.concept-leader',
  apiVersion: 1,
  routes: [
    { id: 'concept-leader', path: '/concept-leader', component: ConceptLeader },
  ],
  navigation: [
    { id: 'concept-leader', routeId: 'concept-leader', label: '概念龙头', icon: IconLeader },
  ],
}

export default extension
