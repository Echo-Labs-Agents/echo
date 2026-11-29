// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// Minimal Uniswap v4 PoolManager surface used here (ABI-compatible with v4-core: Currency and IHooks
/// are plain addresses on the wire, BalanceDelta is an int256 packing amount0 << 128 | amount1).
interface IPoolManagerLite {
    struct PoolKey {
        address currency0;
        address currency1;
        uint24 fee;
        int24 tickSpacing;
        address hooks;
    }

    struct SwapParams {
        bool zeroForOne;
        int256 amountSpecified; // negative = exact input
        uint160 sqrtPriceLimitX96;
    }

    function unlock(bytes calldata data) external returns (bytes memory);
    function swap(PoolKey memory key, SwapParams memory params, bytes calldata hookData) external returns (int256);
    function sync(address currency) external;
    function settle() external payable returns (uint256);
    function take(address currency, address to, uint256 amount) external;
    function extsload(bytes32 slot) external view returns (bytes32);
}

/// @title EchoBuyback
/// @notice Buys $ECHO with HYPE from its Uniswap v4 pool and burns every token it buys, in one transaction.
///         - Only `operator` (the buyback wallet) can buy, at most `maxPerBuy` HYPE per call.
///         - Bought $ECHO is taken straight from the PoolManager to the dead address: it never touches this
///           contract or the operator, so it can't be sold or sent anywhere else.
///         - The pool price may move at most `maxSlippageBps` in one buy (a v4 price limit, so no quote is
///           needed); if the limit is reached the swap stops early and the unused HYPE is refunded.
///         - Everything is immutable. To change a cap, deploy a new one.
contract EchoBuyback {
    address public constant DEAD = 0x000000000000000000000000000000000000dEaD;
    uint160 internal constant MIN_SQRT_PRICE = 4295128739;
    bytes32 internal constant POOLS_SLOT = bytes32(uint256(6)); // v4-core StateLibrary.POOLS_SLOT

    IPoolManagerLite public immutable manager;
    address public immutable token; // $ECHO (currency1; currency0 is native HYPE)
    uint24 public immutable fee;
    int24 public immutable tickSpacing;
    address public immutable hooks;
    bytes32 public immutable poolId;
    address public immutable operator;
    uint256 public immutable maxPerBuy;
    uint16 public immutable maxSlippageBps;

    uint256 public totalSpent;  // HYPE (wei) spent on buybacks
    uint256 public totalBurned; // $ECHO (wei) burned
    uint256 public buys;
    bool internal _buying;

    event BuybackBurned(uint256 hypeIn, uint256 echoBurned, uint256 refund, uint160 priceLimit);

    error NotOperator();
    error BadAmount();
    error NotManager();
    error BadPool();
    error BadDelta();
    error Slippage();
    error RefundFailed();

    constructor(
        address _manager,
        address _token,
        uint24 _fee,
        int24 _tickSpacing,
        address _hooks,
        bytes32 _poolId,
        address _operator,
        uint256 _maxPerBuy,
        uint16 _maxSlippageBps
    ) {
        if (_manager == address(0) || _token == address(0) || _operator == address(0)) revert BadPool();
        if (_maxPerBuy == 0 || _maxSlippageBps == 0 || _maxSlippageBps > 2000) revert BadAmount();
        manager = IPoolManagerLite(_manager);
        token = _token;
        fee = _fee;
        tickSpacing = _tickSpacing;
        hooks = _hooks;
        operator = _operator;
        maxPerBuy = _maxPerBuy;
        maxSlippageBps = _maxSlippageBps;
        // the pool id is the hash of its key: a wrong fee/spacing/hook can't slip through
        if (keccak256(abi.encode(address(0), _token, _fee, _tickSpacing, _hooks)) != _poolId) revert BadPool();
        poolId = _poolId;
    }

    function key() public view returns (IPoolManagerLite.PoolKey memory) {
        return IPoolManagerLite.PoolKey(address(0), token, fee, tickSpacing, hooks);
    }

    /// Current pool price (sqrtPriceX96), read from the PoolManager's storage like v4's StateLibrary.
    function sqrtPriceX96() public view returns (uint160) {
        bytes32 slot0 = manager.extsload(keccak256(abi.encodePacked(poolId, POOLS_SLOT)));
        return uint160(uint256(slot0));
    }

    /// Lowest price the swap may push to. Buying $ECHO with HYPE (zeroForOne) lowers sqrtPrice;
    /// price ~ sqrtPrice^2, so a price move of s bps is a sqrtPrice move of ~s/2 bps.
    function priceLimit() public view returns (uint160) {
        uint256 p = sqrtPriceX96();
        if (p == 0) revert BadPool();
        uint256 lim = (p * (20_000 - uint256(maxSlippageBps))) / 20_000;
        return lim <= MIN_SQRT_PRICE ? MIN_SQRT_PRICE + 1 : uint160(lim);
    }

    /// Buy $ECHO with msg.value HYPE and burn all of it. `minOut` is an optional extra floor (0 = rely
    /// on the price limit). Returns how much $ECHO was burned.
    function buyAndBurn(uint256 minOut) external payable returns (uint256 burned) {
        if (msg.sender != operator) revert NotOperator();
        if (msg.value == 0 || msg.value > maxPerBuy) revert BadAmount();
        uint160 limit = priceLimit();
        _buying = true;
        bytes memory r = manager.unlock(abi.encode(msg.value, minOut, limit));
        _buying = false;
        (uint256 spent, uint256 out) = abi.decode(r, (uint256, uint256));
        uint256 refund = msg.value - spent;
        if (refund > 0) {
            (bool ok,) = operator.call{value: refund}("");
            if (!ok) revert RefundFailed();
        }
        totalSpent += spent;
        totalBurned += out;
        buys += 1;
        emit BuybackBurned(spent, out, refund, limit);
        return out;
    }

    function unlockCallback(bytes calldata data) external returns (bytes memory) {
        if (msg.sender != address(manager) || !_buying) revert NotManager();
        (uint256 amountIn, uint256 minOut, uint160 limit) = abi.decode(data, (uint256, uint256, uint160));
        int256 delta = manager.swap(
            key(), IPoolManagerLite.SwapParams(true, -int256(amountIn), limit), ""
        );
        int128 a0 = int128(delta >> 128); // HYPE: negative = we owe it
        int128 a1 = int128(delta);        // $ECHO: positive = we're owed it
        if (a0 > 0 || a1 <= 0) revert BadDelta();
        uint256 spent = uint256(uint128(-a0));
        uint256 out = uint256(uint128(a1));
        if (spent > amountIn) revert BadDelta();
        if (out < minOut) revert Slippage();
        manager.sync(address(0));
        manager.settle{value: spent}();
        manager.take(token, DEAD, out);
        return abi.encode(spent, out);
    }

}
