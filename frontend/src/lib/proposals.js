export function canConfirm(proposal, now = Date.now() / 1000) {
  return Boolean(proposal?.id && proposal?.version && proposal.status === 'displayed' && proposal.expires_at > now)
}
