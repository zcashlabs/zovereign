package frontend

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/zcash/lightwalletd/common"
	"github.com/zcash/lightwalletd/walletrpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

func TestZovereignScanStart(t *testing.T) {
	hash := strings.Repeat("ab", 32)
	rawHash, err := hex.DecodeString(hash)
	if err != nil {
		t.Fatal(err)
	}
	previous := common.RawRequest
	t.Cleanup(func() { common.RawRequest = previous })
	for _, tc := range []struct {
		name       string
		activation uint64
		request    *walletrpc.BlockID
		height     int
		replyHash  string
		want       codes.Code
	}{
		{"regtest genesis", 1, &walletrpc.BlockID{Hash: rawHash}, 0, hash, codes.OK},
		{"mainnet scan start", 419200, &walletrpc.BlockID{Height: 419199}, 419199, hash, codes.OK},
		{"missing active tree", 1, &walletrpc.BlockID{Height: 1}, 1, hash, codes.InvalidArgument},
		{"unknown activation", 0, &walletrpc.BlockID{Hash: rawHash}, 0, hash, codes.InvalidArgument},
		{"wrong height", 419200, &walletrpc.BlockID{Height: 419200}, 419199, hash, codes.InvalidArgument},
		{"wrong genesis", 1, &walletrpc.BlockID{Hash: rawHash}, 0, strings.Repeat("cd", 32), codes.InvalidArgument},
		{"malformed hash", 419200, &walletrpc.BlockID{Height: 419199}, 419199, "", codes.InvalidArgument},
	} {
		t.Run(tc.name, func(t *testing.T) {
			common.RawRequest = func(_ context.Context, method string, _ []json.RawMessage) (json.RawMessage, error) {
				if method != "z_gettreestate" {
					t.Fatalf("unexpected RPC %s", method)
				}
				return json.RawMessage(fmt.Sprintf(`{"height":%d,"hash":"%s","time":1234}`, tc.height, tc.replyHash)), nil
			}
			server := lwdStreamer{chainName: "test", saplingActivation: tc.activation}
			tree, err := server.GetTreeState(context.Background(), tc.request)
			if status.Code(err) != tc.want {
				t.Fatalf("expected %s, got %v", tc.want, err)
			}
			if err == nil && (tree.Height != uint64(tc.height) || tree.Hash != hash ||
				tree.Time != 1234 || tree.Network != "test" || tree.SaplingTree != "") {
				t.Fatalf("unexpected activation predecessor: %v", tree)
			}
		})
	}
}
