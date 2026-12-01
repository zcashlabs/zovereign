// Zovereign's wallet RPC concurrency controls, compiled into its pinned lightwalletd.
package cmd

import (
	"context"
	"fmt"
	"os"
	"strconv"
	"strings"
	"sync"

	"github.com/spf13/cobra"
	"github.com/zcash/lightwalletd/walletrpc"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
)

type walletAdmission struct {
	maxRPCs, maxScans int
	mu                sync.Mutex
	active, scans     int
}

func configuredLimit(name string, fallback int) (int, error) {
	value, ok := os.LookupEnv(name)
	if !ok {
		return fallback, nil
	}
	n, err := strconv.Atoi(value)
	if err != nil || n < 1 || n > 4096 {
		return 0, fmt.Errorf("%s must be an integer from 1 through 4096", name)
	}
	return n, nil
}

func walletLimits() (*walletAdmission, error) {
	total, err := configuredLimit("ZOVEREIGN_MAX_ACTIVE_RPCS", 32)
	if err != nil {
		return nil, err
	}
	scans, err := configuredLimit("ZOVEREIGN_MAX_BLOCK_SCANS", 4)
	if err != nil {
		return nil, err
	}
	if scans >= total {
		return nil, fmt.Errorf("ZOVEREIGN_MAX_BLOCK_SCANS must be below ZOVEREIGN_MAX_ACTIVE_RPCS to leave room for other wallet requests")
	}
	return &walletAdmission{maxRPCs: total, maxScans: scans}, nil
}

func init() {
	// The supervisor can reject invalid overrides before the first snapshot download.
	rootCmd.AddCommand(&cobra.Command{
		Use: "check-wallet-limits", Short: "Validate Zovereign wallet RPC concurrency limits",
		Args: cobra.NoArgs, RunE: func(cmd *cobra.Command, _ []string) error {
			limits, err := walletLimits()
			if err != nil {
				return err
			}
			cmd.Printf("Max active RPCs: %d; max simultaneous scans: %d\n", limits.maxRPCs, limits.maxScans)
			return nil
		},
	})
}

func blockScan(method string) bool {
	switch "/" + strings.TrimPrefix(method, "/") {
	case walletrpc.CompactTxStreamer_GetBlockRange_FullMethodName,
		walletrpc.CompactTxStreamer_GetBlockRangeNullifiers_FullMethodName,
		walletrpc.CompactTxStreamer_GetTaddressTransactions_FullMethodName,
		walletrpc.CompactTxStreamer_GetTaddressTxids_FullMethodName:
		return true
	}
	return false
}

func (a *walletAdmission) acquire(scan bool) error {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.active >= a.maxRPCs {
		return status.Error(codes.ResourceExhausted, "wallet RPC capacity is busy; retry later")
	}
	if scan && a.scans >= a.maxScans {
		return status.Error(codes.ResourceExhausted, "wallet scan capacity is busy; retry later")
	}
	a.active++
	if scan {
		a.scans++
	}
	return nil
}

func (a *walletAdmission) release(scan bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.active--
	if scan {
		a.scans--
	}
}

func (a *walletAdmission) unary(ctx context.Context, req any, info *grpc.UnaryServerInfo, handler grpc.UnaryHandler) (any, error) {
	if err := a.acquire(false); err != nil {
		return nil, err
	}
	defer a.release(false)
	if info.FullMethod == walletrpc.CompactTxStreamer_GetLightdInfo_FullMethodName {
		if err := grpc.SetHeader(ctx, metadata.Pairs(
			"x-zovereign-max-active-rpcs", strconv.Itoa(a.maxRPCs),
			"x-zovereign-max-block-scans", strconv.Itoa(a.maxScans),
		)); err != nil {
			return nil, err
		}
	}
	return handler(ctx, req)
}

func (a *walletAdmission) stream(srv any, stream grpc.ServerStream, info *grpc.StreamServerInfo, handler grpc.StreamHandler) error {
	scan := blockScan(info.FullMethod)
	if err := a.acquire(scan); err != nil {
		return err
	}
	// A slow reader occupies one slot until the handler returns, including on cancellation.
	defer a.release(scan)
	return handler(srv, stream)
}
