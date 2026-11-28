import {expect,it,vi} from "vitest";
import {canLeaveManualWorkspace} from "./useManualNavigationGuard";
it("retained parent return skips only the dirty prompt and still consults write protection",()=>{
  const canLeave=vi.fn((dirty:boolean)=>!dirty);
  const current={dirty:true,writes:{canLeave},retainedPreviewRoute:"/manual-albums/a"};
  expect(canLeaveManualWorkspace(current,"/manual-albums/a")).toBe(true);
  expect(canLeave).toHaveBeenLastCalledWith(false);
  canLeave.mockReturnValue(false);
  expect(canLeaveManualWorkspace(current,"/manual-albums/a")).toBe(false);
});
it("other albums, routes, missing preview and explicit navigation retain the dirty guard",()=>{
  const canLeave=vi.fn((dirty:boolean)=>!dirty);
  const current={dirty:true,writes:{canLeave},retainedPreviewRoute:"/manual-albums/a"};
  for(const path of ["/browse","/manual-albums/b","/manual-albums/a/selection/s","/assets/x"]){
    expect(canLeaveManualWorkspace(current,path)).toBe(false);
    expect(canLeave).toHaveBeenLastCalledWith(true);
  }
  expect(canLeaveManualWorkspace({...current,retainedPreviewRoute:null},"/manual-albums/a")).toBe(false);
  expect(canLeaveManualWorkspace(current,"/manual-albums/a",true)).toBe(false);
});
