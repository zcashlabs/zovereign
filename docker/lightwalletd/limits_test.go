package cmd

import (
	"context"
	"errors"
	"io"
	"net"
	"testing"
	"time"

	pb "github.com/zcash/lightwalletd/walletrpc"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
)

type walletFixture struct {
	pb.UnimplementedCompactTxStreamerServer
	finishScan chan struct{}
}

func (f *walletFixture) GetBlockRange(span *pb.BlockRange, stream pb.CompactTxStreamer_GetBlockRangeServer) error {
	for height := span.Start.Height; height <= span.End.Height; height++ {
		if err := stream.Send(&pb.CompactBlock{Height: height}); err != nil {
			return err
		}
		if height == span.Start.Height {
			select {
			case <-stream.Context().Done():
				return stream.Context().Err()
			case <-f.finishScan:
			}
		}
	}
	return nil
}

func (*walletFixture) GetLightdInfo(context.Context, *pb.Empty) (*pb.LightdInfo, error) {
	return &pb.LightdInfo{ChainName: "main", BlockHeight: 12}, nil
}

func (*walletFixture) GetMempoolStream(_ *pb.Empty, stream pb.CompactTxStreamer_GetMempoolStreamServer) error {
	if err := stream.Send(&pb.RawTransaction{}); err != nil {
		return err
	}
	<-stream.Context().Done()
	return stream.Context().Err()
}

func TestZovereignAdmission(t *testing.T) {
	t.Setenv("ZOVEREIGN_MAX_ACTIVE_RPCS", "3")
	t.Setenv("ZOVEREIGN_MAX_BLOCK_SCANS", "1")
	a, err := walletLimits()
	if err != nil {
		t.Fatal(err)
	}
	listener := bufconn.Listen(1 << 16)
	srv := grpc.NewServer(grpc.UnaryInterceptor(a.unary), grpc.StreamInterceptor(a.stream))
	fixture := &walletFixture{finishScan: make(chan struct{})}
	pb.RegisterCompactTxStreamerServer(srv, fixture)
	go srv.Serve(listener)
	t.Cleanup(srv.Stop)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	t.Cleanup(cancel)
	client := func() pb.CompactTxStreamerClient {
		conn, err := grpc.NewClient("passthrough:///wallet-fixture",
			grpc.WithTransportCredentials(insecure.NewCredentials()),
			grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) { return listener.DialContext(ctx) }))
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { conn.Close() })
		return pb.NewCompactTxStreamerClient(conn)
	}
	first, second := client(), client()
	span := &pb.BlockRange{Start: &pb.BlockID{Height: 10}, End: &pb.BlockID{Height: 12}}
	scan, err := first.GetBlockRange(ctx, span)
	if err != nil {
		t.Fatal(err)
	}
	if block, err := scan.Recv(); err != nil || block.Height != 10 {
		t.Fatalf("first block: %v, %v", block, err)
	}
	other, err := second.GetBlockRangeNullifiers(ctx, span)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := other.Recv(); status.Code(err) != codes.ResourceExhausted {
		t.Fatalf("extra scan: %v", err)
	}
	var header metadata.MD
	if _, err := second.GetLightdInfo(ctx, &pb.Empty{}, grpc.Header(&header)); err != nil {
		t.Fatal(err)
	}
	for key, want := range map[string]string{"x-zovereign-max-active-rpcs": "3", "x-zovereign-max-block-scans": "1"} {
		if v := header.Get(key); len(v) != 1 || v[0] != want {
			t.Fatalf("header %s = %v", key, v)
		}
	}
	// With two other RPCs active the global cap is shared across both connections.
	readers, stopReaders := context.WithCancel(ctx)
	defer stopReaders()
	for _, c := range []pb.CompactTxStreamerClient{first, second} {
		s, err := c.GetMempoolStream(readers, &pb.Empty{})
		if err != nil {
			t.Fatal(err)
		}
		if _, err = s.Recv(); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := second.GetLightdInfo(ctx, &pb.Empty{}); status.Code(err) != codes.ResourceExhausted {
		t.Fatalf("global budget: %v", err)
	}
	stopReaders()
	close(fixture.finishScan)
	for _, want := range []uint64{11, 12} {
		b, err := scan.Recv()
		if err != nil || b.Height != want {
			t.Fatalf("continuing original scan: %v, %v", b, err)
		}
	}
	if _, err := scan.Recv(); !errors.Is(err, io.EOF) {
		t.Fatalf("scan completion: %v", err)
	}
	// The server can observe client cancellation slightly later than the client.
	for {
		a.mu.Lock()
		idle := a.active == 0 && a.scans == 0
		a.mu.Unlock()
		if idle {
			break
		}
		select {
		case <-ctx.Done():
			t.Fatal("cancelled handler retained a slot")
		case <-time.After(time.Millisecond):
		}
	}
	next, err := second.GetBlockRange(ctx, span)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = next.Recv(); err != nil {
		t.Fatal(err)
	}
}

func TestZovereignFailedScanReleasesSlot(t *testing.T) {
	a := &walletAdmission{maxRPCs: 3, maxScans: 1}
	info := &grpc.StreamServerInfo{FullMethod: pb.CompactTxStreamer_GetBlockRange_FullMethodName}
	err := a.stream(nil, nil, info, func(any, grpc.ServerStream) error {
		if got := status.Code(a.acquire(true)); got != codes.ResourceExhausted {
			t.Fatalf("second scan while first active: %v", got)
		}
		return context.Canceled
	})
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("scan error: %v", err)
	}
	if err := a.acquire(true); err != nil {
		t.Fatalf("scan slot after cancellation: %v", err)
	}
	a.release(true)
}

func TestZovereignScanMethods(t *testing.T) {
	for _, method := range []string{
		pb.CompactTxStreamer_GetBlockRange_FullMethodName, pb.CompactTxStreamer_GetBlockRangeNullifiers_FullMethodName,
		pb.CompactTxStreamer_GetTaddressTransactions_FullMethodName, pb.CompactTxStreamer_GetTaddressTxids_FullMethodName,
	} {
		if !blockScan(method) {
			t.Errorf("missing scan method %s", method)
		}
	}
	if blockScan(pb.CompactTxStreamer_GetBlock_FullMethodName) {
		t.Error("a single compact block should only use a general slot")
	}
}

func TestZovereignInvalidLimits(t *testing.T) {
	for _, values := range [][2]string{{"0", "1"}, {"32", "0"}, {"4097", "1"}, {"32", "32"}, {"3", "4"}, {"x", "1"}, {"2", ""}} {
		t.Setenv("ZOVEREIGN_MAX_ACTIVE_RPCS", values[0])
		t.Setenv("ZOVEREIGN_MAX_BLOCK_SCANS", values[1])
		if _, err := walletLimits(); err == nil {
			t.Errorf("accepted invalid limits %v", values)
		}
	}
}
