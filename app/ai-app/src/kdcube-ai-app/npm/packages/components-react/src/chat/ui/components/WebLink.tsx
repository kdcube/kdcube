import type { CSSProperties, ReactNode } from 'react'
import { webAddress } from '@kdcube/components-core/chat'

/** A row that leads to an address somebody else wrote. Anything but a web address stays a plain row. */
export function WebLink({ href, className, style, children }: {
  href: string
  className?: string
  style?: CSSProperties
  children: ReactNode
}) {
  const address = webAddress(href)
  if (!address) return <div className={className} style={style}>{children}</div>
  return (
    <a href={address} target="_blank" rel="noreferrer" className={className} style={style}>
      {children}
    </a>
  )
}
