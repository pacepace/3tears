package numbers

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"os"
	"path/filepath"

	"go.etcd.io/etcd/etcdutl/v3/snapshot"
	"go.uber.org/zap"
)

// minRevisionBump is etcd's own guidance for a week-old snapshot at 1,500
// writes a second: 1,000,000,000. A smaller bump could let a revision, and so
// a writer's token, be handed out twice.
const minRevisionBump = 1_000_000_000

// Restore makes one copy's data directory from a snapshot with etcd's own
// restore. Every revision is bumped and marked compacted, so no token handed
// out before the snapshot was taken can match again. It leaves the restore
// marker: once the copy is up, appends stay refused cluster-wide until
// scripts/numbers/restore-floor.sh sets every log's floor. All three copies
// restore the same file with the same bump, and so get the same restore id.
func Restore(snapshotPath, dataDir, name, peerURL, initialCluster string, bump uint64) (string, error) {
	if bump < minRevisionBump {
		return "", fmt.Errorf("revision bump %d is below %d. Fix: use at least %d", bump, minRevisionBump, minRevisionBump)
	}
	f, err := os.Open(snapshotPath)
	if err != nil {
		return "", err
	}
	h := sha256.New()
	_, err = io.Copy(h, f)
	f.Close()
	if err != nil {
		return "", err
	}
	id := fmt.Sprintf("%s-%d", hex.EncodeToString(h.Sum(nil))[:16], bump)
	if err := snapshot.NewV3(zap.NewNop()).Restore(snapshot.RestoreConfig{
		SnapshotPath: snapshotPath, Name: name, OutputDataDir: dataDir, PeerURLs: []string{peerURL},
		InitialCluster: initialCluster, InitialClusterToken: clusterToken, RevisionBump: bump, MarkCompacted: true,
	}); err != nil {
		return "", err
	}
	return id, os.WriteFile(filepath.Join(dataDir, restoreMarker), []byte(id+"\n"), 0o600)
}

// SnapshotStatus reads a snapshot file's revision, key count and hash; the
// snapshot script uses it as its check that the file is whole.
func SnapshotStatus(path string) (snapshot.Status, error) {
	return snapshot.NewV3(zap.NewNop()).Status(path)
}
