package icloud

import "context"

// ListWithIdentity returns the identity used by a successful account-bound HME
// request. It never authenticates or returns a saved identity without readback.
// The DSID is private host state and must not be exposed in dashboard responses.
func (c *HideMyEmailClient) ListWithIdentity(ctx context.Context) (*HideMyEmailInfo, string, error) {
	if !c.SessionActive() {
		return nil, "", ErrHMEAuthenticationRequired
	}
	dsid := c.session.DSID
	info, err := c.List(ctx)
	if err != nil {
		return nil, "", err
	}
	if !c.SessionActive() || c.session.DSID != dsid {
		return nil, "", ErrHMEAuthenticationRequired
	}
	return info, dsid, nil
}
