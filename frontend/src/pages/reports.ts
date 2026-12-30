import '@/features/reports/review'
import '@/features/reports/detail'
import '@/features/reports/model-output'
import { mountComponent } from '@/app/mount'
import SourceReview from '@/features/reports/SourceReview.vue'
import ImageReview from '@/features/reports/ImageReview.vue'

const imageRoot = document.querySelector<HTMLElement>('[data-image-review-root]')
if (imageRoot) mountComponent(imageRoot, ImageReview, {})

const sourceRoot = document.querySelector<HTMLElement>('[data-source-review-root]')
if (sourceRoot?.dataset.sourceReviewUrl) {
  mountComponent(sourceRoot, SourceReview, { endpoint: sourceRoot.dataset.sourceReviewUrl })
}

const auditRoot = document.querySelector<HTMLElement>('[data-report-audit]')
if (auditRoot) auditRoot.dataset.componentReady = 'true'
